"""PostgreSQL backstops of the waiting-room screen settings (migration 0060).

Protected guarantees: INV-QUEUE-DISPLAY-001 (a display code is shown by at most one
active queue of an organization; codes and rooms are well formed) and INV-QUEUE-TURN-001
restated for ``per_day`` (with sessions the number continues across the day's sessions,
never reused, consecutive under concurrency; ``per_session`` still restarts per session).

Plausible defects that must turn this red: the partial unique index missing or covering
inactive queues (a closed queue would block the letter forever) or other organizations;
a lower-case code or a 41-character room stored; ``per_day`` still restarting at 1 in
the afternoon; ``per_session`` changed by the new trigger; a mid-day switch to
``per_day`` handing out a number the morning already gave; two concurrent ``per_day``
admissions in different sessions getting the same number (no shared serialization).

Execution boundary: direct SQL on PostgreSQL 18 (the trigger and the index are the
claim); concurrency uses two independent connections with the first one holding the
day-counter row lock until the second is observed waiting on it.
"""

import threading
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


def _org(conn: PgConnection) -> UUID:
    return cast(
        UUID,
        _one(
            conn,
            "INSERT INTO request_engine.organizations (organization_key, display_name) "
            "VALUES (%s, 'Consultorio') RETURNING id",
            (f"display-{uuid4().hex}",),
        ),
    )


def _queue(conn: PgConnection, org: UUID, numbering: str = "per_session") -> UUID:
    return cast(
        UUID,
        _one(
            conn,
            "INSERT INTO request_engine.service_queues (organization_id, queue_key, "
            "display_name, ticket_numbering) VALUES (%s, %s, 'Consulta', %s) RETURNING id",
            (org, f"q-{uuid4().hex}", numbering),
        ),
    )


def _sessions(conn: PgConnection, org: UUID, queue: UUID) -> tuple[UUID, UUID]:
    principal = _one(
        conn,
        "INSERT INTO request_engine.principals (organization_id, principal_kind, "
        "external_subject) VALUES (%s, 'human', %s) RETURNING id",
        (org, f"display-{uuid4().hex}"),
    )
    ids = [
        cast(
            UUID,
            _one(
                conn,
                "INSERT INTO request_engine.queue_sessions (organization_id, service_queue_id, "
                "display_name, iso_weekdays, starts_at, ends_at, created_by_principal_id, "
                "updated_by_principal_id) VALUES (%s, %s, %s, ARRAY[1,2,3,4,5,6,7]::smallint[], "
                "%s, %s, %s, %s) RETURNING id",
                (org, queue, name, start, end, principal, principal),
            ),
        )
        for name, start, end in (("Mañana", "00:00", "12:00"), ("Tarde", "12:00", None))
    ]
    return ids[0], ids[1]


def _turn(conn: PgConnection, org: UUID, queue: UUID, session: UUID | None) -> int:
    party = _one(
        conn,
        "INSERT INTO request_engine.parties (organization_id, party_kind, display_name) "
        "VALUES (%s, 'person', %s) RETURNING id",
        (org, f"Paciente {uuid4().hex[:6]}"),
    )
    return cast(
        int,
        _one(
            conn,
            "INSERT INTO request_engine.queue_entries (organization_id, service_queue_id, "
            "subject_party_id, queue_session_id) VALUES (%s, %s, %s, %s) "
            "RETURNING ticket_number",
            (org, queue, party, session),
        ),
    )


def test_per_day_continues_across_sessions_and_per_session_still_restarts(
    admin_conn: PgConnection,
) -> None:
    org = _org(admin_conn)
    per_session = _queue(admin_conn, org)
    morning, afternoon = _sessions(admin_conn, org, per_session)
    assert [
        _turn(admin_conn, org, per_session, morning),
        _turn(admin_conn, org, per_session, morning),
        _turn(admin_conn, org, per_session, afternoon),
    ] == [1, 2, 1]

    per_day = _queue(admin_conn, org, "per_day")
    day_morning, day_afternoon = _sessions(admin_conn, org, per_day)
    assert [
        _turn(admin_conn, org, per_day, day_morning),
        _turn(admin_conn, org, per_day, day_morning),
        _turn(admin_conn, org, per_day, day_afternoon),
        _turn(admin_conn, org, per_day, day_morning),
    ] == [1, 2, 3, 4]
    assert _turn(admin_conn, org, per_day, None) == 5


def test_switch_to_per_day_mid_day_never_repeats_a_number(admin_conn: PgConnection) -> None:
    org = _org(admin_conn)
    queue = _queue(admin_conn, org)
    morning, afternoon = _sessions(admin_conn, org, queue)
    assert [_turn(admin_conn, org, queue, morning) for _ in range(3)] == [1, 2, 3]
    assert _turn(admin_conn, org, queue, afternoon) == 1
    admin_conn.execute(
        "UPDATE request_engine.service_queues SET ticket_numbering = 'per_day' WHERE id = %s",
        (queue,),
    )
    # The morning already gave 1-3: the day continues at 4, not at 2.
    assert _turn(admin_conn, org, queue, afternoon) == 4
    assert _turn(admin_conn, org, queue, morning) == 5


def test_display_code_unique_among_active_queues_and_shapes_checked(
    admin_conn: PgConnection,
) -> None:
    org, other_org = _org(admin_conn), _org(admin_conn)
    first, second = _queue(admin_conn, org), _queue(admin_conn, org)
    foreign = _queue(admin_conn, other_org)
    set_code = "UPDATE request_engine.service_queues SET display_code = %s WHERE id = %s"
    admin_conn.execute(set_code, ("B", first))
    admin_conn.execute(set_code, ("B", foreign))  # another business may use B
    with pytest.raises(Error) as taken:
        admin_conn.execute(set_code, ("B", second))
    assert taken.value.sqlstate == "23505"
    assert taken.value.diag.constraint_name == "service_queues_display_code_uq"
    # A closed queue keeps its letter as history and frees it for an active one...
    admin_conn.execute(
        "UPDATE request_engine.service_queues SET active = false WHERE id = %s", (first,)
    )
    admin_conn.execute(set_code, ("B", second))
    # ...and cannot be reopened while another active queue shows it.
    with pytest.raises(Error) as reopened:
        admin_conn.execute(
            "UPDATE request_engine.service_queues SET active = true WHERE id = %s", (first,)
        )
    assert reopened.value.sqlstate == "23505"
    for statement, value in (
        (set_code, "b"),
        (set_code, "ABC"),
        ("UPDATE request_engine.service_queues SET room_label = %s WHERE id = %s", "x" * 41),
        ("UPDATE request_engine.service_queues SET room_label = %s WHERE id = %s", " Sala "),
        ("UPDATE request_engine.service_queues SET ticket_numbering = %s WHERE id = %s", "x"),
        ("UPDATE request_engine.service_queues SET display_names = %s WHERE id = %s", "full"),
    ):
        with pytest.raises(Error) as refused:
            admin_conn.execute(statement, (value, second))  # type: ignore[arg-type]
        assert refused.value.sqlstate == "23514", (statement, value)


@pytest.mark.concurrency
def test_concurrent_per_day_admissions_in_two_sessions_get_distinct_numbers(
    admin_conn: PgConnection, pg_conninfo: str
) -> None:
    org = _org(admin_conn)
    queue = _queue(admin_conn, org, "per_day")
    morning, afternoon = _sessions(admin_conn, org, queue)
    assert _turn(admin_conn, org, queue, morning) == 1
    holder = Connection[Any].connect(pg_conninfo)
    waiter = Connection[Any].connect(pg_conninfo, autocommit=True)
    results: dict[str, object] = {}
    try:
        holder_number = _turn(holder, org, queue, morning)  # holds the day-counter row lock
        waiter_pid = waiter.info.backend_pid

        def admit() -> None:
            try:
                results["number"] = _turn(waiter, org, queue, afternoon)
            except Exception as exc:  # pragma: no cover - surfaced by the assertion below
                results["error"] = exc

        thread = threading.Thread(target=admit)
        thread.start()
        for _ in range(500):
            waiting = admin_conn.execute(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (waiter_pid,)
            ).fetchone()
            if waiting == ("Lock",):
                break
            threading.Event().wait(0.01)
        else:
            raise AssertionError("the second admission did not wait on the day counter")
        holder.commit()
        thread.join(timeout=10)
    finally:
        holder.close()
        waiter.close()
    assert "error" not in results, results
    assert (holder_number, results["number"]) == (2, 3)
    assert admin_conn.execute(
        "SELECT array_agg(ticket_number ORDER BY ticket_number) FROM request_engine.queue_entries "
        "WHERE service_queue_id = %s",
        (queue,),
    ).fetchone() == ([1, 2, 3],)
