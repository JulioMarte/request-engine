"""ADR 0030: two desks giving the last place of a session serialize on the queue lock.

Protected guarantees: INV-QUEUE-FUTURE-001 (a session's cap is never exceeded, also
under concurrency) and INV-QUEUE-SESSION-001 (numbers are consecutive per session).

Plausible defects that must turn this red: the session count read before the queue lock
(both see one free place and both insert: three turns in a session of two), or the
session counter shared or skipped (the winner not getting number 2).

Execution boundary: two independent runtime-role transactions held behind a third
connection's lock on the ServiceQueue row, released together (deterministic barrier on
``pg_stat_activity`` lock waits), PostgreSQL 18.
"""

from datetime import date, timedelta
from typing import cast
from uuid import UUID, uuid4

import pytest

from request_engine.modules.queue.adapters.db.issue_turn_commands import PostgresIssueTurnCommands
from request_engine.modules.queue.application.commands.configure_sessions import IssueTurnCommand
from request_engine.modules.queue.application.errors import QueueTurnNotAdmissible
from request_engine.modules.queue.contracts.service_queue import QueueEntry
from request_engine.platform.db.session import SessionFactory

from .triage_race_support import race_behind_queue_lock
from .triage_scenario import PgConnection, create_party, create_world


def _issue(
    commands: PostgresIssueTurnCommands,
    organization_id: UUID,
    principal_id: UUID,
    queue_id: UUID,
    party: UUID,
    day: date,
    session_id: UUID,
) -> IssueTurnCommand:
    return IssueTurnCommand(
        organization_id=organization_id,
        principal_id=principal_id,
        queue_id=queue_id,
        subject_party_id=party,
        presence="remote",
        service_date=day,
        queue_session_id=session_id,
        idempotency_key=f"issue-{uuid4().hex}",
    )


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.postgres
@pytest.mark.concurrency
@pytest.mark.invariant
async def test_last_place_of_a_session_goes_to_exactly_one_desk(
    admin_conn: PgConnection,
    app_session_factory: SessionFactory,
) -> None:
    organization_id, principal_id, queue_id, _ = create_world(admin_conn, 0)
    row = admin_conn.execute(
        "SELECT (clock_timestamp() AT TIME ZONE "
        "request_engine.service_queue_timezone(%s, %s))::date",
        (organization_id, queue_id),
    ).fetchone()
    assert row is not None
    day = cast(date, row[0]) + timedelta(days=1)
    admin_conn.execute(
        "INSERT INTO request_engine.service_queue_policies (organization_id, "
        "service_queue_id, ordering, remote_tickets, on_site_reserved_percent, "
        "max_tickets_per_contact_per_day, missed_turn, approaching_ahead_present, "
        "approaching_lead_minutes, max_auto_notices_per_ticket, advance_days, "
        "updated_by_principal_id) VALUES (%s, %s, 'arrival', true, 0, 2, 'keep_place', 2, "
        "45, 4, 7, %s)",
        (organization_id, queue_id, principal_id),
    )
    session_row = admin_conn.execute(
        "INSERT INTO request_engine.queue_sessions (organization_id, service_queue_id, "
        "display_name, iso_weekdays, starts_at, turn_cap, created_by_principal_id, "
        "updated_by_principal_id) VALUES (%s, %s, 'Mañana', ARRAY[1,2,3,4,5,6,7]::smallint[], "
        "'08:00', 2, %s, %s) RETURNING id",
        (organization_id, queue_id, principal_id, principal_id),
    ).fetchone()
    assert session_row is not None
    session_id = cast(UUID, session_row[0])
    commands = PostgresIssueTurnCommands(app_session_factory)
    first = await commands.issue_turn(
        _issue(
            commands,
            organization_id,
            principal_id,
            queue_id,
            create_party(admin_conn, organization_id, "Primera"),
            day,
            session_id,
        )
    )
    assert first.ticket_number == 1
    contenders = [create_party(admin_conn, organization_id, f"Desk {n}") for n in range(2)]
    results = await race_behind_queue_lock(
        admin_conn,
        organization_id,
        queue_id,
        *(
            commands.issue_turn(
                _issue(commands, organization_id, principal_id, queue_id, party, day, session_id)
            )
            for party in contenders
        ),
    )
    winners = [item for item in results if isinstance(item, QueueEntry)]
    losers = [item for item in results if isinstance(item, QueueTurnNotAdmissible)]
    assert len(winners) == 1 and len(losers) == 1, results
    assert winners[0].ticket_number == 2
    assert losers[0].reason == "session_cap_reached"
    assert admin_conn.execute(
        "SELECT count(*), max(ticket_number) FROM request_engine.queue_entries "
        "WHERE organization_id = %s AND queue_session_id = %s AND status <> 'cancelled'",
        (organization_id, session_id),
    ).fetchone() == (2, 2)
    assert admin_conn.execute(
        "SELECT last_number FROM request_engine.queue_session_day_counters "
        "WHERE organization_id = %s AND queue_session_id = %s",
        (organization_id, session_id),
    ).fetchone() == (2,)
    # The refused desk request is a durable, contact-free demand fact.
    assert admin_conn.execute(
        "SELECT reason, joined_via FROM request_engine.queue_turn_refusals "
        "WHERE organization_id = %s",
        (organization_id,),
    ).fetchall() == [("session_cap_reached", "staff")]
