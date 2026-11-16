"""PostgreSQL backstops of queue turns (migrations 0026 and 0030).

Protected guarantees: INV-QUEUE-TURN-001 (number and day assigned by the counter and
never rewritten), INV-QUEUE-TURN-002 (a present turn never becomes remote again),
INV-QUEUE-TURN-004 (a waiting entry becomes no-show only through the end-of-day close).

Plausible defects that must turn this red: the trigger accepting a caller-chosen number,
a renumbering UPDATE, an UPDATE that erases an arrival, a waiting -> no_show transition
outside the day close, or an on-site entry stored without an arrival.

Execution boundary: direct SQL on PostgreSQL 18 proves the database backstops
themselves (the commands are proven over HTTP in tests/e2e/test_queue_turns_http.py).
"""

from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from psycopg import Connection, Error

PgConnection = Connection[Any]

pytestmark = [pytest.mark.postgres, pytest.mark.invariant, pytest.mark.adversarial]


def _one(conn: PgConnection, sql: str, params: tuple[object, ...]) -> Any:
    row = conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
    assert row is not None
    return row[0]


def _world(conn: PgConnection) -> tuple[UUID, UUID, UUID, UUID]:
    org = cast(
        UUID,
        _one(
            conn,
            "INSERT INTO request_engine.organizations (organization_key, display_name) "
            "VALUES (%s, 'Turnos') RETURNING id",
            (f"turns-{uuid4().hex}",),
        ),
    )
    queue = cast(
        UUID,
        _one(
            conn,
            "INSERT INTO request_engine.service_queues (organization_id, queue_key, "
            "display_name) VALUES (%s, %s, 'Fila') RETURNING id",
            (org, f"q-{uuid4().hex}"),
        ),
    )
    parties = [
        cast(
            UUID,
            _one(
                conn,
                "INSERT INTO request_engine.parties (organization_id, party_kind, "
                "display_name) VALUES (%s, 'person', %s) RETURNING id",
                (org, name),
            ),
        )
        for name in ("A", "B")
    ]
    return org, queue, parties[0], parties[1]


def test_counter_assigns_numbers_and_guards_freeze_number_day_and_arrival(
    admin_conn: PgConnection,
) -> None:
    org, queue, first, second = _world(admin_conn)
    remote = cast(
        UUID,
        _one(
            admin_conn,
            "INSERT INTO request_engine.queue_entries (organization_id, service_queue_id, "
            "subject_party_id, joined_presence) VALUES (%s, %s, %s, 'remote') RETURNING id",
            (org, queue, first),
        ),
    )
    present = cast(
        UUID,
        _one(
            admin_conn,
            "INSERT INTO request_engine.queue_entries (organization_id, service_queue_id, "
            "subject_party_id) VALUES (%s, %s, %s) RETURNING id",
            (org, queue, second),
        ),
    )
    rows = {
        row[0]: (row[1], row[2])
        for row in admin_conn.execute(
            "SELECT id, ticket_number, arrived_at IS NULL FROM request_engine.queue_entries "
            "WHERE id = ANY(%s)",
            ([remote, present],),
        ).fetchall()
    }
    assert rows == {remote: (1, True), present: (2, False)}

    with pytest.raises(Error) as chosen:
        admin_conn.execute(
            "INSERT INTO request_engine.queue_entries (organization_id, service_queue_id, "
            "subject_party_id, ticket_number) VALUES (%s, %s, %s, 99)",
            (org, queue, second),
        )
    assert chosen.value.sqlstate == "23514"
    for statement in (
        "UPDATE request_engine.queue_entries SET ticket_number = 7, revision = revision + 1 "
        "WHERE id = %s",
        "UPDATE request_engine.queue_entries SET service_date = service_date + 1, "
        "revision = revision + 1 WHERE id = %s",
        "UPDATE request_engine.queue_entries SET arrived_at = NULL, revision = revision + 1 "
        "WHERE id = %s",
        "UPDATE request_engine.queue_entries SET status = 'no_show', revision = revision + 1 "
        "WHERE id = %s",
    ):
        with pytest.raises(Error) as refused:
            admin_conn.execute(statement, (present,))  # type: ignore[arg-type]
        assert refused.value.sqlstate == "23514", statement

    # The day close is the only way a waiting entry becomes no-show.
    admin_conn.execute(
        "UPDATE request_engine.queue_entries SET status = 'no_show', "
        "day_closed_at = clock_timestamp(), revision = revision + 1 WHERE id = %s",
        (remote,),
    )
    assert (
        _one(admin_conn, "SELECT status FROM request_engine.queue_entries WHERE id = %s", (remote,))
        == "no_show"
    )
    with pytest.raises(Error) as on_site_without_arrival:
        admin_conn.execute(
            "INSERT INTO request_engine.queue_entries (organization_id, service_queue_id, "
            "subject_party_id, admitted_at) VALUES (%s, %s, %s, clock_timestamp())",
            (org, queue, first),
        )
        # a present admission defaults its arrival to admission: force the missing arrival
        admin_conn.execute(
            "UPDATE request_engine.queue_entries SET arrived_at = NULL, "
            "revision = revision + 1 WHERE subject_party_id = %s AND status = 'waiting'",
            (first,),
        )
    assert on_site_without_arrival.value.sqlstate == "23514"


def test_session_numbering_freezes_the_session_and_queue_facts_are_immutable(
    admin_conn: PgConnection,
) -> None:
    """ADR 0030 (migration 0053): INV-QUEUE-SESSION-001 and INV-QUEUE-RELEASE-001.

    Plausible defects: one counter shared by the day and its sessions; a turn moved to
    another session afterwards (its number would collide there); a delay, release or
    refusal fact edited or deleted after the patient was told.
    """

    org, queue, first, second = _world(admin_conn)
    principal = cast(
        UUID,
        _one(
            admin_conn,
            "INSERT INTO request_engine.principals (organization_id, principal_kind, "
            "external_subject) VALUES (%s, 'human', %s) RETURNING id",
            (org, f"desk-{uuid4().hex}"),
        ),
    )
    sessions = [
        cast(
            UUID,
            _one(
                admin_conn,
                "INSERT INTO request_engine.queue_sessions (organization_id, "
                "service_queue_id, display_name, iso_weekdays, starts_at, "
                "created_by_principal_id, updated_by_principal_id) VALUES "
                "(%s, %s, %s, ARRAY[1,2,3,4,5,6,7]::smallint[], %s, %s, %s) RETURNING id",
                (org, queue, name, start, principal, principal),
            ),
        )
        for name, start in (("Mañana", "08:00"), ("Tarde", "14:00"))
    ]

    def admit(party: UUID, session: UUID | None) -> tuple[UUID, int]:
        row = admin_conn.execute(
            "INSERT INTO request_engine.queue_entries (organization_id, service_queue_id, "
            "subject_party_id, joined_presence, queue_session_id) "
            "VALUES (%s, %s, %s, 'remote', %s) RETURNING id, ticket_number",
            (org, queue, party, session),
        ).fetchone()
        assert row is not None
        return cast(UUID, row[0]), cast(int, row[1])

    third, fourth = (
        cast(
            UUID,
            _one(
                admin_conn,
                "INSERT INTO request_engine.parties (organization_id, party_kind, "
                "display_name) VALUES (%s, 'person', %s) RETURNING id",
                (org, name),
            ),
        )
        for name in ("C", "D")
    )
    morning, morning_number = admit(first, sessions[0])
    _, afternoon_number = admit(second, sessions[1])
    _, whole_day_number = admit(third, None)
    assert (morning_number, afternoon_number, whole_day_number) == (1, 1, 1)
    _, second_morning = admit(fourth, sessions[0])
    assert second_morning == 2

    with pytest.raises(Error) as moved:
        admin_conn.execute(
            "UPDATE request_engine.queue_entries SET queue_session_id = %s, "
            "revision = revision + 1 WHERE id = %s",
            (sessions[1], morning),
        )
    assert moved.value.sqlstate == "23514"

    delay = _one(
        admin_conn,
        "INSERT INTO request_engine.queue_session_delays (organization_id, "
        "service_queue_id, queue_session_id, service_date, starts_at, "
        "created_by_principal_id) VALUES (%s, %s, %s, current_date, clock_timestamp(), %s) "
        "RETURNING id",
        (org, queue, sessions[0], principal),
    )
    for statement in (
        "UPDATE request_engine.queue_session_delays SET reason = 'x' WHERE id = %s",
        "DELETE FROM request_engine.queue_session_delays WHERE id = %s",
    ):
        with pytest.raises(Error) as frozen:
            admin_conn.execute(statement, (delay,))  # type: ignore[arg-type]
        assert frozen.value.sqlstate == "23514", statement
