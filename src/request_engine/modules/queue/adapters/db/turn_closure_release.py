"""A closed day releases the turns of that day and tells each patient (ADR 0030, F7).

«Nunca se le quita el turno a nadie sin avisar»: when a Location closes (hours exception)
or the queue's professional will not be there (resource schedule exception) for a range
that covers a turn's whole session (or its whole day, without sessions), the waiting
turn is cancelled and an immutable ``queue_entry_releases`` fact says why; each released
patient gets one ``queue_turn_released`` notice and the assistant offers another day
(``queue_turn_availability``). A partial closure (a late start) releases nothing: it is a
delay, told by ``queue_session_delay_report``.

One tenant transaction for the closure; queues are locked in id order (the same root every
admission and call locks first), then their waiting entries are updated. Re-running it
(an Outbox retry) releases nothing new and answers the same notices.
Called turns, turns being served and turns of a past day are never touched.
"""

from datetime import date, datetime, timedelta
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.queue_session_store import load_sessions
from request_engine.modules.queue.adapters.db.turn_admission import (
    DayHours,
    day_hours,
    session_window,
)
from request_engine.modules.queue.adapters.db.turn_day_start import queue_timezone
from request_engine.modules.queue.adapters.db.turn_order import queue_service_day
from request_engine.modules.queue.contracts.turn_notices import TurnClosure, TurnNotice
from request_engine.modules.queue.domain.display import ticket_code
from request_engine.modules.queue.domain.turn_sessions import sessions_on
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.outbox.postgres import append_outbox

RELEASED = "queue_turn_released"
# Not counted against the per-turn cap; one per turn.
_UNCAPPED_TURN_CAP = 10


class PostgresTurnClosureRelease:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def release_for_closure(self, closure: TurnClosure) -> tuple[TurnNotice, ...]:
        async with tenant_transaction(self._session_factory, closure.organization_id) as session:
            for queue_id in await _affected_queues(session, closure):
                await _release_queue(session, closure, queue_id)
            return await _released_notices(session, closure)


async def _affected_queues(session: AsyncSession, closure: TurnClosure) -> tuple[UUID, ...]:
    column = "location_id" if closure.kind == "location_closed" else "resource_id"
    target = closure.location_id if closure.kind == "location_closed" else closure.resource_id
    if target is None:
        return ()
    rows = await session.execute(
        text(
            "SELECT id FROM request_engine.service_queues "
            f"WHERE organization_id = :organization_id AND {column} = :target "
            "ORDER BY id"
        ),
        {"organization_id": closure.organization_id, "target": target},
    )
    return tuple(cast(UUID, row[0]) for row in rows.all())


async def _release_queue(session: AsyncSession, closure: TurnClosure, queue_id: UUID) -> int:
    organization_id = closure.organization_id
    await session.execute(
        text(
            "SELECT 1 FROM request_engine.service_queues "
            "WHERE organization_id = :organization_id AND id = :queue_id FOR UPDATE"
        ),
        {"organization_id": organization_id, "queue_id": queue_id},
    )
    today = await queue_service_day(session, organization_id, queue_id)
    timezone = await queue_timezone(session, organization_id, queue_id)
    zone = ZoneInfo(timezone)
    first = max(today, closure.start_at.astimezone(zone).date())
    last = (closure.end_at - timedelta(microseconds=1)).astimezone(zone).date()
    if last < first:
        return 0
    candidates = (
        await session.execute(
            text(
                """
                SELECT e.id, e.service_date, e.queue_session_id
                  FROM request_engine.queue_entries e
                 WHERE e.organization_id = :organization_id AND e.service_queue_id = :queue_id
                   AND e.status = 'waiting' AND e.service_date BETWEEN :first AND :last
                   AND NOT EXISTS (
                       SELECT 1 FROM request_engine.queue_entry_releases r
                        WHERE r.organization_id = e.organization_id
                          AND r.queue_entry_id = e.id)
                 ORDER BY e.service_date, e.admitted_at, e.id
                 FOR UPDATE OF e
                """
            ),
            {
                "organization_id": organization_id,
                "queue_id": queue_id,
                "first": first,
                "last": last,
            },
        )
    ).all()
    if not candidates:
        return 0
    sessions = await load_sessions(session, organization_id, queue_id, include_inactive=True)
    hours_by_day: dict[date, DayHours] = {}
    released = 0
    for entry_id, service_date, session_id in candidates:
        day = cast(date, service_date)
        if day not in hours_by_day:
            hours_by_day[day] = await day_hours(session, organization_id, queue_id, day)
        chosen = next((item for item in sessions if item.id == session_id), None)
        start, end = session_window(
            day, timezone, hours_by_day[day], sessions_on(sessions, day), chosen
        )
        if closure.start_at <= start and closure.end_at >= end:
            await _release_entry(session, closure, queue_id, cast(UUID, entry_id), day)
            released += 1
    return released


async def _release_entry(
    session: AsyncSession, closure: TurnClosure, queue_id: UUID, entry_id: UUID, day: date
) -> None:
    params = {"organization_id": closure.organization_id, "entry_id": entry_id}
    await session.execute(
        text(
            """
            UPDATE request_engine.queue_entries
               SET status = 'cancelled', revision = revision + 1, updated_at = clock_timestamp()
             WHERE organization_id = :organization_id AND id = :entry_id AND status = 'waiting'
            """
        ),
        params,
    )
    await session.execute(
        text(
            """
            INSERT INTO request_engine.queue_entry_releases (
                organization_id, queue_entry_id, release_kind, closure_id, closure_start_at,
                closure_end_at, patient_reason
            ) VALUES (
                :organization_id, :entry_id, :kind, :closure_id, :start_at, :end_at, :reason
            )
            """
        ),
        {
            **params,
            "kind": closure.kind,
            "closure_id": closure.closure_id,
            "start_at": closure.start_at,
            "end_at": closure.end_at,
            "reason": closure.patient_reason,
        },
    )
    await append_outbox(
        session,
        organization_id=closure.organization_id,
        event_type="queue.entry_released.v1",
        aggregate_kind="QueueEntry",
        aggregate_id=entry_id,
        payload={
            "queue_entry_id": str(entry_id),
            "queue_id": str(queue_id),
            "service_date": day.isoformat(),
            "closure_id": str(closure.closure_id),
            "release_kind": closure.kind,
        },
    )


async def _released_notices(session: AsyncSession, closure: TurnClosure) -> tuple[TurnNotice, ...]:
    rows = (
        (
            await session.execute(
                text(
                    """
                    SELECT r.queue_entry_id, r.release_kind, r.patient_reason,
                           r.closure_start_at, r.closure_end_at,
                           e.subject_party_id, e.ticket_number, e.service_date,
                           e.queue_session_id, qs.display_name AS session_display_name,
                           q.id AS queue_id, q.display_name AS queue_display_name,
                           q.display_code,
                           l.display_name AS location_name,
                           request_engine.service_queue_timezone(q.organization_id, q.id) AS tz
                      FROM request_engine.queue_entry_releases r
                      JOIN request_engine.queue_entries e
                        ON e.organization_id = r.organization_id AND e.id = r.queue_entry_id
                      JOIN request_engine.service_queues q
                        ON q.organization_id = e.organization_id AND q.id = e.service_queue_id
                      LEFT JOIN request_engine.locations l
                        ON l.organization_id = q.organization_id AND l.id = q.location_id
                      LEFT JOIN request_engine.queue_sessions qs
                        ON qs.organization_id = e.organization_id AND qs.id = e.queue_session_id
                     WHERE r.organization_id = :organization_id AND r.closure_id = :closure_id
                     ORDER BY e.service_date, e.admitted_at, e.id
                    """
                ),
                {"organization_id": closure.organization_id, "closure_id": closure.closure_id},
            )
        )
        .mappings()
        .all()
    )
    notices: list[TurnNotice] = []
    for row in rows:
        day = cast(date, row["service_date"])
        timezone = cast(str, row["tz"])
        # Useful until the end of the turn's day (local).
        expires = datetime.combine(day + timedelta(days=1), datetime.min.time(), ZoneInfo(timezone))
        session_id = cast(UUID | None, row["queue_session_id"])
        notices.append(
            TurnNotice(
                organization_id=closure.organization_id,
                queue_entry_id=cast(UUID, row["queue_entry_id"]),
                recipient_party_id=cast(UUID, row["subject_party_id"]),
                purpose=RELEASED,
                max_per_purpose=1,
                max_auto_per_turn=_UNCAPPED_TURN_CAP,
                render_context={
                    "queue_id": str(row["queue_id"]),
                    "queue_display_name": cast(str, row["queue_display_name"]),
                    "location_name": cast(str | None, row["location_name"]),
                    "timezone": timezone,
                    "service_date": day.isoformat(),
                    "queue_entry_id": str(row["queue_entry_id"]),
                    "ticket_number": int(row["ticket_number"]),
                    "display_code": cast(str | None, row["display_code"]),
                    "ticket_code": ticket_code(
                        cast(str | None, row["display_code"]), int(row["ticket_number"])
                    ),
                    "queue_session_id": str(session_id) if session_id else None,
                    "session_display_name": cast(str | None, row["session_display_name"]),
                    "closure_kind": cast(str, row["release_kind"]),
                    "patient_reason": cast(str | None, row["patient_reason"]),
                    "closure_start_at": cast(datetime, row["closure_start_at"]).isoformat(),
                    "closure_end_at": cast(datetime, row["closure_end_at"]).isoformat(),
                },
                expires_at=expires,
            )
        )
    return tuple(notices)
