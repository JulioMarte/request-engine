"""Availability of a queue's days and per-session metrics (ADR 0030, F3 and F10).

Both are reads in one tenant transaction without locks: an availability answer is
advisory (the admission re-checks everything under the queue lock), and metrics are
history. Counts only; nothing identifies a patient.
"""

from datetime import date, datetime, time, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.queue_session_store import load_sessions
from request_engine.modules.queue.adapters.db.service_queue_commands import lock_active_queue
from request_engine.modules.queue.adapters.db.turn_admission import (
    covering_closure,
    day_hours,
    queue_local_now,
    session_window,
)
from request_engine.modules.queue.adapters.db.turn_day_start import turn_day_start
from request_engine.modules.queue.adapters.db.turn_order import queue_service_day
from request_engine.modules.queue.adapters.db.turn_policy_store import load_turn_policy
from request_engine.modules.queue.application.queries.turn_days import (
    DayAvailability,
    QueueAvailability,
    QueueMetrics,
    SessionAvailability,
    SessionDayMetrics,
)
from request_engine.modules.queue.application.turn_day_errors import QueueDayRangeInvalid
from request_engine.modules.queue.domain.turn_policy import QueueTurnPolicy
from request_engine.modules.queue.domain.turn_sessions import (
    QueueSession,
    session_ended,
    sessions_on,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction

MAX_AVAILABILITY_DAYS = 62
MAX_METRICS_DAYS = 92
DEFAULT_METRICS_DAYS = 7
FUTURE_DAY_REASONS = ("future_day_not_supported", "beyond_advance_days")

_GIVEN = text(
    """
    SELECT service_date, queue_session_id,
           count(*) FILTER (WHERE status <> 'cancelled'),
           count(*) FILTER (WHERE status <> 'cancelled' AND joined_presence = 'remote')
      FROM request_engine.queue_entries
     WHERE organization_id = :organization_id AND service_queue_id = :queue_id
       AND service_date BETWEEN :from_date AND :to_date
     GROUP BY service_date, queue_session_id
    """
)


def _left(cap: int | None, given: int) -> int | None:
    return None if cap is None else max(cap - given, 0)


def _min_left(*values: int | None) -> int | None:
    known = [value for value in values if value is not None]
    return min(known) if known else None


class PostgresTurnAvailabilityReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def availability(
        self, organization_id: UUID, queue_id: UUID, from_date: date | None, days: int | None
    ) -> QueueAvailability:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            await lock_active_queue(session, organization_id, queue_id, for_update=False)
            today = await queue_service_day(session, organization_id, queue_id)
            policy = (await load_turn_policy(session, organization_id, queue_id)).policy
            first = from_date or today
            count = days if days is not None else policy.advance_days + 1
            if first < today:
                raise QueueDayRangeInvalid("past_day")
            if not 1 <= count <= MAX_AVAILABILITY_DAYS:
                raise QueueDayRangeInvalid("days_out_of_range")
            last = first + timedelta(days=count - 1)
            local_now, timezone = await queue_local_now(session, organization_id, queue_id)
            sessions = await load_sessions(session, organization_id, queue_id)
            given = {
                (cast(date, row[0]), cast(UUID | None, row[1])): (int(row[2]), int(row[3]))
                for row in (
                    await session.execute(
                        _GIVEN,
                        {
                            "organization_id": organization_id,
                            "queue_id": queue_id,
                            "from_date": first,
                            "to_date": last,
                        },
                    )
                ).all()
            }
            result: list[DayAvailability] = []
            for offset in range(count):
                result.append(
                    await _day(
                        session,
                        organization_id=organization_id,
                        queue_id=queue_id,
                        service_date=first + timedelta(days=offset),
                        today=today,
                        local_time=local_now.time(),
                        timezone=timezone,
                        policy=policy,
                        sessions=sessions,
                        given=given,
                    )
                )
            return QueueAvailability(
                queue_id=queue_id,
                today=today,
                advance_days=policy.advance_days,
                remote_tickets=policy.remote_tickets,
                days=tuple(result),
            )


async def _day(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    service_date: date,
    today: date,
    local_time: time,
    timezone: str,
    policy: QueueTurnPolicy,
    sessions: tuple[QueueSession, ...],
    given: dict[tuple[date, UUID | None], tuple[int, int]],
) -> DayAvailability:
    day_sessions = sessions_on(sessions, service_date)
    hours = await day_hours(session, organization_id, queue_id, service_date)
    closed: str | None = None
    if sessions and not day_sessions:
        closed = "no_session"
    elif hours.location_has_hours and hours.opens is None:
        closed = "no_hours"
    else:
        windows = [
            session_window(service_date, timezone, hours, day_sessions, item)
            for item in (day_sessions or (None,))
        ]
        kinds = [
            await covering_closure(session, organization_id, queue_id, start, end)
            for start, end in windows
        ]
        if all(kind is not None for kind in kinds):
            closed = kinds[0]
    day_total = sum(value[0] for key, value in given.items() if key[0] == service_date)
    day_remote = sum(value[1] for key, value in given.items() if key[0] == service_date)
    day_left = _left(policy.daily_cap, day_total)
    day_remote_left = _left(policy.remote_cap(), day_remote)
    entries: list[SessionAvailability] = []
    for item in day_sessions or (None,):
        session_id = item.id if item is not None else None
        total, remote = (
            given.get((service_date, session_id), (0, 0))
            if item is not None
            else (day_total, day_remote)
        )
        cap = item.turn_cap if item is not None else policy.daily_cap
        remote_cap = (
            (cap * (100 - policy.on_site_reserved_percent)) // 100
            if item is not None and cap is not None
            else (policy.remote_cap() if item is None else None)
        )
        start = await turn_day_start(
            session,
            organization_id=organization_id,
            queue_id=queue_id,
            service_date=service_date,
            queue_session_id=session_id,
            timezone=timezone,
        )
        entries.append(
            SessionAvailability(
                queue_session_id=session_id,
                display_name=item.display_name if item is not None else None,
                starts_at=item.starts_at if item is not None else hours.opens,
                ends_at=item.ends_at if item is not None else hours.closes,
                turn_cap=cap,
                remote_cap=remote_cap,
                turns_given=total,
                remote_turns_given=remote,
                places_left=_min_left(_left(cap, total), day_left),
                remote_places_left=_min_left(_left(remote_cap, remote), day_remote_left),
                remote_opens_at=(
                    (item.remote_opens_at if item is not None else None) or policy.remote_open_at
                ),
                planned_start_at=start.planned_start_at,
                reported_start_at=start.reported_start_at if start.delayed else None,
            )
        )
    refusal = _remote_refusal(service_date, today, local_time, policy, closed, day_sessions)
    return DayAvailability(
        service_date=service_date,
        open=closed is None,
        closed_reason=closed,
        remote_turns=refusal is None,
        remote_refusal=refusal,
        sessions=tuple(entries),
    )


def _remote_refusal(
    service_date: date,
    today: date,
    local_time: time,
    policy: QueueTurnPolicy,
    closed: str | None,
    day_sessions: tuple[QueueSession, ...],
) -> str | None:
    """Why a remote turn cannot be asked for that day (``None``: it can, places allowing)."""

    if closed is not None:
        return "day_closed"
    if not policy.remote_tickets:
        return "remote_turns_disabled"
    if service_date > today:
        if policy.advance_days == 0:
            return "future_day_not_supported"
        if service_date > today + timedelta(days=policy.advance_days):
            return "beyond_advance_days"
    elif day_sessions and all(
        session_ended(day_sessions, item, local_time) for item in day_sessions
    ):
        return "session_closed_for_today"
    return None


_ENTRY_METRICS = text(
    """
    SELECT e.service_date, e.queue_session_id, qs.display_name,
           count(*) AS given,
           count(*) FILTER (WHERE e.joined_presence = 'remote') AS remote,
           count(*) FILTER (WHERE e.joined_presence IS DISTINCT FROM 'remote') AS on_site,
           count(*) FILTER (WHERE e.called_at IS NOT NULL) AS called,
           count(*) FILTER (WHERE e.status IN ('serving', 'completed')) AS served,
           count(*) FILTER (WHERE e.status = 'no_show') AS no_show,
           count(*) FILTER (WHERE e.status = 'cancelled' AND r.queue_entry_id IS NULL)
               AS cancelled,
           count(r.queue_entry_id) AS released,
           min(e.called_at) AS first_call, max(e.called_at) AS last_call
      FROM request_engine.queue_entries e
      LEFT JOIN request_engine.queue_sessions qs
        ON qs.organization_id = e.organization_id AND qs.id = e.queue_session_id
      LEFT JOIN request_engine.queue_entry_releases r
        ON r.organization_id = e.organization_id AND r.queue_entry_id = e.id
     WHERE e.organization_id = :organization_id AND e.service_queue_id = :queue_id
       AND e.service_date BETWEEN :from_date AND :to_date
     GROUP BY e.service_date, e.queue_session_id, qs.display_name
    """
)

_PACE_METRICS = text(
    """
    WITH calls AS (
        SELECT service_date, queue_session_id, called_at,
               lag(called_at) OVER (PARTITION BY service_date, queue_session_id
                                    ORDER BY called_at, id) AS previous
          FROM request_engine.queue_entries
         WHERE organization_id = :organization_id AND service_queue_id = :queue_id
           AND service_date BETWEEN :from_date AND :to_date AND called_at IS NOT NULL
    )
    SELECT service_date, queue_session_id,
           percentile_cont(0.5) WITHIN GROUP (
               ORDER BY extract(epoch FROM called_at - previous) / 60.0)::float8,
           count(*)
      FROM calls
     WHERE previous IS NOT NULL
       AND called_at - previous BETWEEN interval '60 seconds' AND interval '90 minutes'
     GROUP BY service_date, queue_session_id
    """
)

_VISITOR_METRICS = text(
    """
    WITH calls AS (
        SELECT e.service_date, e.queue_session_id, e.called_at,
               lead(e.called_at) OVER (PARTITION BY e.service_date, e.queue_session_id
                                       ORDER BY e.called_at, e.id) AS next_call,
               (SELECT p.priority FROM request_engine.queue_entry_priorities p
                 WHERE p.organization_id = e.organization_id AND p.queue_entry_id = e.id
                 ORDER BY p.created_at DESC, p.id DESC LIMIT 1) AS priority
          FROM request_engine.queue_entries e
         WHERE e.organization_id = :organization_id AND e.service_queue_id = :queue_id
           AND e.service_date BETWEEN :from_date AND :to_date AND e.called_at IS NOT NULL
    )
    SELECT service_date, queue_session_id, count(*),
           (sum(extract(epoch FROM next_call - called_at) / 60.0) FILTER (
               WHERE next_call - called_at BETWEEN interval '60 seconds' AND interval '90 minutes'
           ))::float8
      FROM calls
     WHERE priority = 'visitor'
     GROUP BY service_date, queue_session_id
    """
)

_REFUSALS = text(
    """
    SELECT f.requested_date, f.queue_session_id, qs.display_name, f.reason, count(*)
      FROM request_engine.queue_turn_refusals f
      LEFT JOIN request_engine.queue_sessions qs
        ON qs.organization_id = f.organization_id AND qs.id = f.queue_session_id
     WHERE f.organization_id = :organization_id AND f.service_queue_id = :queue_id
       AND f.requested_date BETWEEN :from_date AND :to_date
     GROUP BY f.requested_date, f.queue_session_id, qs.display_name, f.reason
    """
)

# Requests for another day are counted by when they were asked (their requested day may
# lie far beyond the window): «12 personas pidieron número para otro día esta semana».
_FUTURE_REFUSALS = text(
    """
    SELECT count(*) FILTER (WHERE reason = ANY(:future_reasons)), count(*)
      FROM request_engine.queue_turn_refusals
     WHERE organization_id = :organization_id AND service_queue_id = :queue_id
       AND (created_at AT TIME ZONE
            request_engine.service_queue_timezone(organization_id, service_queue_id))::date
           BETWEEN :from_date AND :to_date
    """
)


class PostgresQueueMetricsReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def metrics(
        self, organization_id: UUID, queue_id: UUID, from_date: date | None, to_date: date | None
    ) -> QueueMetrics:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            await lock_active_queue(session, organization_id, queue_id, for_update=False)
            today = await queue_service_day(session, organization_id, queue_id)
            last = to_date or today
            first = from_date or last - timedelta(days=DEFAULT_METRICS_DAYS - 1)
            if first > last:
                raise QueueDayRangeInvalid("reversed")
            if (last - first).days + 1 > MAX_METRICS_DAYS:
                raise QueueDayRangeInvalid("days_out_of_range")
            params: dict[str, object] = {
                "organization_id": organization_id,
                "queue_id": queue_id,
                "from_date": first,
                "to_date": last,
            }
            return await _metrics(session, queue_id, first, last, params)


async def _metrics(
    session: AsyncSession,
    queue_id: UUID,
    first: date,
    last: date,
    params: dict[str, object],
) -> QueueMetrics:
    rows: dict[tuple[date, UUID | None], dict[str, object]] = {}

    def slot(service_date: date, session_id: UUID | None, name: str | None) -> dict[str, object]:
        return rows.setdefault(
            (service_date, session_id),
            {"name": name, "refused": {}, "pace": None, "samples": 0, "entry": None},
        )

    for row in (await session.execute(_ENTRY_METRICS, params)).mappings().all():
        slot(row["service_date"], row["queue_session_id"], row["display_name"])["entry"] = row
    for row in (await session.execute(_PACE_METRICS, params)).all():
        target = slot(cast(date, row[0]), cast(UUID | None, row[1]), None)
        target["pace"] = round(float(row[2]), 1) if row[2] is not None else None
        target["samples"] = int(row[3])
    for row in (await session.execute(_VISITOR_METRICS, params)).all():
        target = slot(cast(date, row[0]), cast(UUID | None, row[1]), None)
        target["visitors"] = int(row[2])
        target["visitor_minutes"] = round(float(row[3]), 1) if row[3] is not None else None
    for row in (await session.execute(_REFUSALS, params)).all():
        target = slot(cast(date, row[0]), cast(UUID | None, row[1]), cast(str | None, row[2]))
        refused = cast(dict[str, int], target["refused"])
        refused[str(row[3])] = int(row[4])
        if target["name"] is None:
            target["name"] = row[2]
    future_count, total_count = (
        await session.execute(
            _FUTURE_REFUSALS, {**params, "future_reasons": list(FUTURE_DAY_REASONS)}
        )
    ).one()
    days = tuple(
        _day_metrics(key, value)
        for key, value in sorted(rows.items(), key=lambda item: (item[0][0], str(item[0][1])))
    )
    return QueueMetrics(
        queue_id=queue_id,
        from_date=first,
        to_date=last,
        days=days,
        refused_future_day=int(future_count),
        refused_total=int(total_count),
    )


def _day_metrics(key: tuple[date, UUID | None], value: dict[str, object]) -> SessionDayMetrics:
    entry = value["entry"]
    refused = cast(dict[str, int], value["refused"])

    def number(name: str) -> int:
        return int(entry[name]) if entry is not None else 0  # type: ignore[index]

    return SessionDayMetrics(
        service_date=key[0],
        queue_session_id=key[1],
        session_display_name=cast(str | None, value["name"]),
        turns_given=number("given"),
        remote_turns_given=number("remote"),
        on_site_turns_given=number("on_site"),
        called=number("called"),
        served=number("served"),
        no_show=number("no_show"),
        cancelled=number("cancelled"),
        released=number("released"),
        first_call_at=cast(datetime | None, entry["first_call"]) if entry is not None else None,  # type: ignore[index]
        last_call_at=cast(datetime | None, entry["last_call"]) if entry is not None else None,  # type: ignore[index]
        pace_minutes_median=cast(float | None, value["pace"]),
        pace_samples=int(cast(int, value["samples"])),
        refused=sum(refused.values()),
        refused_by_reason=dict(sorted(refused.items())),
        visitors_called=int(cast(int, value.get("visitors", 0))),
        visitor_minutes=cast(float | None, value.get("visitor_minutes")),
    )
