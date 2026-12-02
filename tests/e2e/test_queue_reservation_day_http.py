"""An appointment enters the line only on its own day (live bug 2026-11-20).

At 6 p.m. the desk checked in an appointment of TOMORROW 8:30 a.m. and the person entered
today's line «con cita a las 8:30 a. m.». Rule: ``queue.check_in`` and ``queue.join`` with
``reservation_id`` require the appointment's start, read in the queue's timezone, to be on
the turn's day (today for an arrival); otherwise ``409 reservation_not_today`` and nothing
is written. Early or late the same day is still an arrival.

Plausible defects that must turn this red: no day check at all (the live bug); a check on
only one of the two paths (desk check-in vs. join); the date compared in UTC instead of the
clinic's timezone (America/Santo_Domingo, UTC-4: run after 8 p.m., tomorrow 8:30 is the
same UTC date as now); a refusal that still writes the entry, the visitor priority, the
attendance or a revision; a same-day appointment refused because it already started (late)
or has not started yet (early); the visitor priority lost on the accepted path.

Execution boundary: owner HTTP operations on the real runtime and PostgreSQL 18; the
appointments are booked through the API and then put on their day with the admin
connection (``reservation_day_support``: a valid prior state, booked earlier for that day).
Oracles: authoritative ``queue_entries``, ``queue_entry_priorities``,
``reservation_attendance``, ``reservations`` and ``outbox_messages`` rows.
"""

from datetime import date, time
from typing import Any, LiteralString, cast
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient

from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext

from .f3_acceptance_assertions import acceptance_actor, seed_walk_in_subject
from .operational_support import PgConnection
from .reservation_day_support import (
    move_reservation_to_earlier_today,
    move_reservation_to_later_today,
    move_reservation_to_tomorrow_at,
)
from .tenant_sandbox import TenantSandbox, auth, client_with_actors, first_slot, seed_tenant_sandbox

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
    pytest.mark.adversarial,
]


def _desk(sandbox: TenantSandbox) -> ActorContext:
    base = acceptance_actor(sandbox)
    return ActorContext(
        base.organization_id,
        base.principal_id,
        base.capabilities | {"queue.join", "queue.subject_override"},
    )


async def _book(client: AsyncClient, sandbox: TenantSandbox, party: UUID, kind: str) -> str:
    slot = await first_slot(client, sandbox)
    response = await client.post(
        "/v1/appointments",
        json={"option_id": slot["option_id"], "subject_party_id": str(party), "visit_kind": kind},
        headers=auth(sandbox, idempotency_key=f"book-{uuid4().hex}"),
    )
    assert response.status_code == 201, response.text
    return cast(str, response.json()["id"])


async def _check_in(client: AsyncClient, sandbox: TenantSandbox, party: UUID, rid: str) -> Any:
    return await client.post(
        f"/v1/queues/{sandbox.queue_id}/check-in",
        json={"subject_party_id": str(party), "reservation_id": rid},
        headers=auth(sandbox, idempotency_key=f"check-in-{uuid4().hex}"),
    )


async def _join(client: AsyncClient, sandbox: TenantSandbox, party: UUID, rid: str) -> Any:
    return await client.post(
        f"/v1/queues/{sandbox.queue_id}/join",
        json={"subject_party_id": str(party), "presence": "on_site", "reservation_id": rid},
        headers=auth(sandbox, idempotency_key=f"join-{uuid4().hex}"),
    )


def _queue_today(conn: PgConnection, sandbox: TenantSandbox) -> date:
    row = conn.execute(
        "SELECT (clock_timestamp() AT TIME ZONE timezone)::date "
        "FROM request_engine.locations WHERE id = %s",
        (sandbox.location_id,),
    ).fetchone()
    assert row is not None
    return cast(date, row[0])


def _local_start(conn: PgConnection, rid: str) -> date:
    row = conn.execute(
        "SELECT (lower(r.during) AT TIME ZONE l.timezone)::date "
        "FROM request_engine.reservations r JOIN request_engine.locations l "
        "ON l.id = r.location_id WHERE r.id = %s",
        (rid,),
    ).fetchone()
    assert row is not None
    return cast(date, row[0])


def _footprint(conn: PgConnection, rid: str) -> tuple[Any, ...]:
    """Everything an admission of this appointment would write."""

    def count(query: LiteralString) -> int:
        row = conn.execute(query, (rid,)).fetchone()
        assert row is not None
        return int(row[0])

    revision = conn.execute(
        "SELECT revision FROM request_engine.reservations WHERE id = %s", (rid,)
    ).fetchone()
    return (
        count("SELECT count(*) FROM request_engine.queue_entries WHERE reservation_id = %s"),
        count(
            "SELECT count(*) FROM request_engine.queue_entry_priorities p "
            "JOIN request_engine.queue_entries e ON e.id = p.queue_entry_id "
            "WHERE e.reservation_id = %s"
        ),
        count(
            "SELECT count(*) FROM request_engine.reservation_attendance WHERE reservation_id = %s"
        ),
        count(
            "SELECT count(*) FROM request_engine.outbox_messages "
            "WHERE event_type IN ('queue.entry_checked_in.v1', 'queue.entry_joined.v1') "
            "AND payload->>'reservation_id' = %s"
        ),
        revision,
    )


def _priorities(conn: PgConnection, entry_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT priority FROM request_engine.queue_entry_priorities WHERE queue_entry_id = %s",
        (entry_id,),
    ).fetchall()
    return [row[0] for row in rows]


@pytest.mark.asyncio
async def test_tomorrows_appointment_is_refused_on_both_paths_and_writes_nothing(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    conn = e2e_admin_conn
    clinic = seed_tenant_sandbox(conn, "reservation-day")
    async with client_with_actors(e2e_session_factory, {clinic.token: _desk(clinic)}) as client:
        party = seed_walk_in_subject(conn, clinic)
        # The live case: a visitador's appointment tomorrow at 8:30 in the clinic's time.
        rid = await _book(client, clinic, party, "medical_visitor")
        move_reservation_to_tomorrow_at(conn, rid, time(8, 30))
        before = _footprint(conn, rid)
        by_desk = await _check_in(client, clinic, party, rid)
        by_join = await _join(client, clinic, party, rid)
        after = _footprint(conn, rid)
        # A booked day far away (the fixtures' 2030 Monday) is refused the same way.
        far_party = seed_walk_in_subject(conn, clinic)
        far = await _book(client, clinic, far_party, "patient")
        far_check_in = await _check_in(client, clinic, far_party, far)
    today = _queue_today(conn, clinic)
    tomorrow = _local_start(conn, rid)
    assert (tomorrow - today).days == 1
    for refused in (by_desk, by_join):
        assert refused.status_code == 409, refused.text
        error = refused.json()["error"]
        assert error["code"] == "reservation_not_today"
        assert error["details"] == {
            "reservation_id": rid,
            "reservation_local_date": tomorrow.isoformat(),
            "service_date": today.isoformat(),
        }
    assert after == before
    assert after[:4] == (0, 0, 0, 0)
    assert far_check_in.status_code == 409, far_check_in.text
    assert far_check_in.json()["error"]["details"]["reservation_local_date"] == "2030-01-07"
    assert conn.execute(
        "SELECT count(*) FROM request_engine.queue_entries WHERE organization_id = %s",
        (clinic.organization_id,),
    ).fetchone() == (0,)


@pytest.mark.asyncio
async def test_todays_appointment_checks_in_early_or_late_and_a_visitor_keeps_its_turn(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    conn = e2e_admin_conn
    clinic = seed_tenant_sandbox(conn, "reservation-today")
    async with client_with_actors(e2e_session_factory, {clinic.token: _desk(clinic)}) as client:
        # A visitador who comes early (the appointment is later today) at the desk.
        visitor = seed_walk_in_subject(conn, clinic)
        visit = await _book(client, clinic, visitor, "medical_visitor")
        move_reservation_to_later_today(conn, visit)
        early = await _check_in(client, clinic, visitor, visit)
        # A patient who comes late (the appointment already started today), through join.
        patient = seed_walk_in_subject(conn, clinic)
        booked = await _book(client, clinic, patient, "patient")
        move_reservation_to_earlier_today(conn, booked)
        late = await _join(client, clinic, patient, booked)
    assert early.status_code == 201, early.text
    assert late.status_code == 201, late.text
    today = _queue_today(conn, clinic)
    assert _local_start(conn, visit) == today == _local_start(conn, booked)
    assert _priorities(conn, early.json()["id"]) == ["visitor"]
    assert _priorities(conn, late.json()["id"]) == []
    for rid, entry in ((visit, early), (booked, late)):
        row = conn.execute(
            "SELECT reservation_id::text, service_date FROM request_engine.queue_entries "
            "WHERE id = %s",
            (entry.json()["id"],),
        ).fetchone()
        assert row == (rid, today)
        assert conn.execute(
            "SELECT status FROM request_engine.reservation_attendance WHERE reservation_id = %s",
            (rid,),
        ).fetchone() == ("checked_in",)
