"""Put a booked appointment on a given civil day: the precondition of an arrival with it.

The shared booking worlds offer slots only on a fixed future Monday (2030-01-07), so a
booked appointment is never "of today". The queue admits an appointment only on its own
civil day in the queue's timezone (``reservation_not_today``, 2026-11-20), so suites that
check one in first move it, with the admin connection, to the day they need in its
location's timezone. That is a valid prior state (somebody booked that slot earlier), not
the outcome under test: the booking, its revision, kind, subject and commitment stay as
the API created them; only the time of the Reservation and of its active CapacityClaims
moves, together, in one transaction.

The positions never overlap on one resource: ``earlier_today`` ends before now,
``later_today`` positions start after now and stay apart, ``tomorrow_at`` is tomorrow.
Run within seconds of local midnight the "today" ranges get tiny; that is the only clock
edge.
"""

from datetime import datetime, time, timedelta
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import Connection

PgConnection = Connection[Any]

_LONGEST = timedelta(minutes=30)


def _clock(conn: PgConnection, reservation_id: UUID | str) -> tuple[datetime, ZoneInfo]:
    row = conn.execute(
        "SELECT clock_timestamp(), l.timezone FROM request_engine.reservations r "
        "JOIN request_engine.locations l "
        "ON l.organization_id = r.organization_id AND l.id = r.location_id "
        "WHERE r.id = %s",
        (reservation_id,),
    ).fetchone()
    assert row is not None, "the appointment to move does not exist"
    zone = ZoneInfo(cast(str, row[1]))
    return cast(datetime, row[0]).astimezone(zone), zone


def _midnight(day: datetime, zone: ZoneInfo, days: int = 0) -> datetime:
    return datetime.combine(day.date() + timedelta(days=days), time.min, zone)


def _move(conn: PgConnection, reservation_id: UUID | str, starts: datetime, ends: datetime) -> None:
    with conn.transaction():
        conn.execute(
            "UPDATE request_engine.reservations SET during = tstzrange(%s, %s, '[)') WHERE id = %s",
            (starts, ends, reservation_id),
        )
        conn.execute(
            "UPDATE request_engine.capacity_claims SET during = tstzrange(%s, %s, '[)') "
            "WHERE reservation_id = %s AND status = 'active'",
            (starts, ends, reservation_id),
        )


def move_reservation_to_later_today(
    conn: PgConnection, reservation_id: UUID | str, *, position: int = 0
) -> None:
    """Position k starts at ``now + remaining * (1 - 1/2**(k+1))`` (remaining = until local
    midnight): still in the future, still today, never into position k + 1."""

    now, zone = _clock(conn, reservation_id)
    remaining = _midnight(now, zone, 1) - now
    starts = now + remaining * (1 - 1 / 2 ** (position + 1))
    _move(conn, reservation_id, starts, starts + min(_LONGEST, remaining / 2 ** (position + 2)))


def move_reservation_to_earlier_today(conn: PgConnection, reservation_id: UUID | str) -> None:
    """Halfway between local midnight and now: today, already started (a late arrival)."""

    now, zone = _clock(conn, reservation_id)
    elapsed = now - _midnight(now, zone)
    starts = now - elapsed / 2
    _move(conn, reservation_id, starts, starts + min(_LONGEST, elapsed / 4))


def move_reservation_to_tomorrow_at(
    conn: PgConnection, reservation_id: UUID | str, local_start: time
) -> None:
    """Tomorrow at ``local_start`` in the location's timezone (the live bug's 8:30)."""

    now, zone = _clock(conn, reservation_id)
    starts = datetime.combine(now.date() + timedelta(days=1), local_start, zone)
    _move(conn, reservation_id, starts, starts + _LONGEST)


def today_window(conn: PgConnection, reservation_id: UUID | str) -> dict[str, str]:
    """Today's day-board window (local midnight to midnight) at the appointment's location."""

    now, zone = _clock(conn, reservation_id)
    start = _midnight(now, zone)
    return {
        "window_start": start.isoformat(),
        "window_end": _midnight(now, zone, 1).isoformat(),
    }
