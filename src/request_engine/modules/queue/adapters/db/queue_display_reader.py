"""The waiting-room display projection of one queue (``queue_display_read``).

Read-only, one tenant transaction. Today (queue timezone) only:

* ``called``: today's called turns, most recent first, at most 5 (statuses called,
  serving, completed, no_show; a turn called and then cancelled is not shown);
* ``next``: waiting turns **in the room** (arrived, not parked by a recall hold) in the
  calling order ``call_next`` uses (``turn_order``), at most 5;
* counts: present waiting turns of today, serving, completed today;
* ``open``: the queue is active and today is not closed (no opening hours that day, a
  queue with sessions none of which runs today, or a location/doctor closure covering
  the session window); ``starts_at`` is the planned start of the current-or-next session
  (else the day's opening); ``delay_starts_at`` a later start the desk reported.

The patient's name is read only when the queue's ``display_names`` is ``short``, and
only to compute the short name here; no other personal field is selected.
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.queue_session_store import load_sessions
from request_engine.modules.queue.adapters.db.turn_admission import (
    covering_closure,
    day_hours,
    queue_local_now,
    session_window,
)
from request_engine.modules.queue.adapters.db.turn_day_start import turn_day_start
from request_engine.modules.queue.adapters.db.turn_order import load_turn_order
from request_engine.modules.queue.adapters.db.turn_policy_store import load_turn_policy
from request_engine.modules.queue.application.errors import QueueNotFound
from request_engine.modules.queue.application.queries.read_queue_display import (
    DisplayCalledTurn,
    DisplayNextTurn,
    QueueDisplay,
)
from request_engine.modules.queue.domain.display import (
    CALLED_LIMIT,
    NEXT_LIMIT,
    DisplayNames,
    short_name,
    ticket_code,
)
from request_engine.modules.queue.domain.turn_sessions import (
    QueueSession,
    session_for_remote_today,
    sessions_on,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction

_QUEUE = text(
    """
    SELECT q.display_name, q.display_code, q.room_label, q.display_names, q.active,
           r.display_name AS resource_display_name, l.display_name AS location_name,
           request_engine.service_queue_timezone(q.organization_id, q.id) AS timezone,
           clock_timestamp() AS generated_at
      FROM request_engine.service_queues q
      LEFT JOIN request_engine.resources r
        ON r.organization_id = q.organization_id AND r.id = q.resource_id
      LEFT JOIN request_engine.locations l
        ON l.organization_id = q.organization_id AND l.id = q.location_id
     WHERE q.organization_id = :organization_id AND q.id = :queue_id
    """
)

_CALLED = text(
    """
    SELECT e.ticket_number, e.called_at,
           CASE WHEN :with_names THEN p.display_name END AS subject_name
      FROM request_engine.queue_entries e
      JOIN request_engine.parties p
        ON p.organization_id = e.organization_id AND p.id = e.subject_party_id
     WHERE e.organization_id = :organization_id AND e.service_queue_id = :queue_id
       AND e.service_date = :today AND e.called_at IS NOT NULL
       AND e.status IN ('called', 'serving', 'completed', 'no_show')
     ORDER BY e.called_at DESC, e.id DESC
     LIMIT :limit
    """
)

_NEXT = text(
    """
    SELECT e.id, e.ticket_number,
           CASE WHEN :with_names THEN p.display_name END AS subject_name
      FROM request_engine.queue_entries e
      JOIN request_engine.parties p
        ON p.organization_id = e.organization_id AND p.id = e.subject_party_id
     WHERE e.organization_id = :organization_id AND e.id = ANY(:ids)
    """
)

_COUNTS = text(
    """
    SELECT count(*) FILTER (WHERE status = 'waiting' AND arrived_at IS NOT NULL
                              AND service_date = :today) AS waiting,
           count(*) FILTER (WHERE status = 'serving') AS serving,
           count(*) FILTER (WHERE status = 'completed' AND service_date = :today) AS served
      FROM request_engine.queue_entries
     WHERE organization_id = :organization_id AND service_queue_id = :queue_id
       AND (service_date = :today OR status = 'serving')
    """
)


class PostgresQueueDisplayReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def queue_display(self, organization_id: UUID, queue_id: UUID) -> QueueDisplay:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            params = {"organization_id": organization_id, "queue_id": queue_id}
            queue = (await session.execute(_QUEUE, params)).mappings().first()
            if queue is None:
                raise QueueNotFound(queue_id)
            local_now, timezone = await queue_local_now(session, organization_id, queue_id)
            today = local_now.date()
            code = cast(str | None, queue["display_code"])
            room = cast(str | None, queue["room_label"])
            with_names = queue["display_names"] == DisplayNames.SHORT.value
            day: dict[str, object] = {**params, "today": today, "with_names": with_names}
            called = (
                (await session.execute(_CALLED, {**day, "limit": CALLED_LIMIT})).mappings().all()
            )
            upcoming = await _next_turns(session, organization_id, queue_id, today, day)
            counts = (await session.execute(_COUNTS, day)).mappings().one()
            start = await _day_start(session, organization_id, queue_id, today, local_now)
            is_open = bool(queue["active"]) and await _day_open(
                session, organization_id, queue_id, today, timezone, start.session_choice
            )
        return QueueDisplay(
            queue_id=queue_id,
            display_name=cast(str, queue["display_name"]),
            display_code=code,
            room_label=room,
            resource_display_name=cast(str | None, queue["resource_display_name"]),
            location_name=cast(str | None, queue["location_name"]),
            timezone=timezone,
            service_date=today,
            open=is_open,
            starts_at=start.planned,
            delay_starts_at=start.reported,
            called=tuple(
                DisplayCalledTurn(
                    ticket_code=ticket_code(code, int(row["ticket_number"])),
                    called_at=cast(datetime, row["called_at"]),
                    room_label=room,
                    short_name=_short(row),
                )
                for row in called
            ),
            next=tuple(
                DisplayNextTurn(
                    ticket_code=ticket_code(code, int(row["ticket_number"])),
                    short_name=_short(row),
                )
                for row in upcoming
            ),
            waiting_count=int(counts["waiting"]),
            in_service_count=int(counts["serving"]),
            served_count=int(counts["served"]),
            generated_at=cast(datetime, queue["generated_at"]),
        )


def _short(row: RowMapping) -> str | None:
    name = cast(str | None, row["subject_name"])
    return short_name(name) if name is not None else None


async def _next_turns(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    today: date,
    day: dict[str, object],
) -> list[RowMapping]:
    policy = (await load_turn_policy(session, organization_id, queue_id)).policy
    order = await load_turn_order(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        service_date=today,
        policy=policy,
    )
    ids = [turn.entry_id for turn in order if turn.present and not turn.held][:NEXT_LIMIT]
    if not ids:
        return []
    rows = (await session.execute(_NEXT, {**day, "ids": ids})).mappings().all()
    by_id = {cast(UUID, row["id"]): row for row in rows}
    return [by_id[entry_id] for entry_id in ids if entry_id in by_id]


@dataclass(frozen=True, slots=True)
class _DayStart:
    # ``None``: no session of the queue runs today (closed today).
    session_choice: tuple[tuple[QueueSession, ...], QueueSession | None] | None
    planned: datetime | None
    reported: datetime | None


async def _day_start(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    today: date,
    local_now: datetime,
) -> _DayStart:
    sessions = await load_sessions(session, organization_id, queue_id)
    day_sessions = sessions_on(sessions, today)
    if sessions and not day_sessions:
        # A queue with sessions, none of which runs today: closed today.
        return _DayStart(None, None, None)
    chosen = session_for_remote_today(day_sessions, local_now.time()) or (
        day_sessions[-1] if day_sessions else None
    )
    start = await turn_day_start(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        service_date=today,
        queue_session_id=chosen.id if chosen is not None else None,
    )
    return _DayStart(
        (day_sessions, chosen),
        start.planned_start_at,
        start.reported_start_at if start.delayed else None,
    )


async def _day_open(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    today: date,
    timezone: str,
    session_choice: tuple[tuple[QueueSession, ...], QueueSession | None] | None,
) -> bool:
    if session_choice is None:
        return False
    hours = await day_hours(session, organization_id, queue_id, today)
    if hours.location_has_hours and hours.opens is None:
        return False
    day_sessions, chosen = session_choice
    start_at, end_at = session_window(today, timezone, hours, day_sessions, chosen)
    return await covering_closure(session, organization_id, queue_id, start_at, end_at) is None
