"""Admission rules of a turn: the day, the session, the clinic's hours and the caps.

Design ``fila`` §3.6 (owner defaults 2026-11-11) extended by ADR 0030 (sessions and
later days). Everything here runs under the service-queue row lock, so the caps and the
counts are exact (two people asking for the last place serialize on that lock).

The day (``plan_turn_day``):

* no past day; a later day only with ``advance_days > 0`` and within it
  (``future_day_not_supported`` / ``beyond_advance_days``); in the room only today;
* a queue with sessions works on the days its sessions run: another weekday is
  ``day_closed``; on a day with several sessions a later-day turn must name one
  (``queue_session_required``); today an arrival goes to the session that already
  started and a remote turn to the first session that has not ended;
* the clinic is open that day: the location has hours that weekday (when it has any
  hours at all) and no active «unavailable» exception (closed day, holiday) nor a block
  of the queue's professional covers the session's window (``day_closed``).

A remote turn (``require_remote_turn_admissible``) additionally needs:

* remote turns on (``remote_tickets``);
* today only: the opening time came (the session's ``remote_opens_at``, else the
  policy's ``remote_open_at``, else the location's first opening of the day) and the
  session (else the location's last closing) has not ended. The desk (``queue.issue_turn``)
  is not bound by the opening time: it answers the phone when it is open;
* the day's cap and the session's cap, each minus the walk-in reserve for remote turns
  (``on_site_reserved_percent``);
* the sender's number has not taken ``max_tickets_per_contact_per_day`` turns that day
  (counted by number value, so a turn taken for a relative counts for the number).

Turns in the room (check-in, walk-ins) are never refused by a cap (as before).
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.queue_session_store import load_sessions
from request_engine.modules.queue.application.errors import QueueTurnNotAdmissible
from request_engine.modules.queue.application.turn_day_errors import (
    QueueSessionNotFound,
    QueueSessionRequired,
)
from request_engine.modules.queue.domain.turn_policy import QueueTurnPolicy
from request_engine.modules.queue.domain.turn_sessions import (
    END_OF_DAY,
    QueueSession,
    effective_end,
    session_ended,
    session_for_arrival,
    session_for_remote_today,
    sessions_on,
)
from request_engine.platform.security.inbound_contact import InboundContact


@dataclass(frozen=True, slots=True)
class TurnDayPlan:
    service_date: date
    today: date
    local_now: datetime
    timezone: str
    session: QueueSession | None
    day_sessions: tuple[QueueSession, ...]

    @property
    def is_today(self) -> bool:
        return self.service_date == self.today

    @property
    def session_id(self) -> UUID | None:
        return self.session.id if self.session is not None else None


@dataclass(frozen=True, slots=True)
class DayHours:
    opens: time | None
    closes: time | None
    location_has_hours: bool


async def plan_turn_day(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    today: date,
    requested_date: date | None,
    requested_session_id: UUID | None,
    presence: str,
    policy: QueueTurnPolicy,
) -> TurnDayPlan:
    service_date = requested_date or today
    if service_date < today:
        raise QueueTurnNotAdmissible(queue_id, "past_day", details=_day(service_date))
    if service_date > today:
        if presence == "on_site":
            raise QueueTurnNotAdmissible(
                queue_id, "on_site_requires_today", details=_day(service_date)
            )
        if policy.advance_days == 0:
            raise QueueTurnNotAdmissible(
                queue_id, "future_day_not_supported", details=_day(service_date)
            )
        max_date = today + timedelta(days=policy.advance_days)
        if service_date > max_date:
            raise QueueTurnNotAdmissible(
                queue_id,
                "beyond_advance_days",
                details={**_day(service_date), "max_date": max_date.isoformat()},
            )
    local_now, timezone = await queue_local_now(session, organization_id, queue_id)
    sessions = await load_sessions(session, organization_id, queue_id)
    day_sessions = sessions_on(sessions, service_date)
    chosen = _choose_session(
        queue_id,
        sessions=sessions,
        day_sessions=day_sessions,
        service_date=service_date,
        is_today=service_date == today,
        local_time=local_now.time(),
        requested_session_id=requested_session_id,
        presence=presence,
    )
    plan = TurnDayPlan(
        service_date=service_date,
        today=today,
        local_now=local_now,
        timezone=timezone,
        session=chosen,
        day_sessions=day_sessions,
    )
    if presence == "remote":
        await require_day_open(session, organization_id, queue_id, plan)
    return plan


def _day(service_date: date) -> dict[str, object]:
    return {"service_date": service_date.isoformat()}


def _choose_session(
    queue_id: UUID,
    *,
    sessions: tuple[QueueSession, ...],
    day_sessions: tuple[QueueSession, ...],
    service_date: date,
    is_today: bool,
    local_time: time,
    requested_session_id: UUID | None,
    presence: str,
) -> QueueSession | None:
    if requested_session_id is not None:
        known = next((item for item in sessions if item.id == requested_session_id), None)
        if known is None:
            raise QueueSessionNotFound(queue_id, requested_session_id)
        if known not in day_sessions:
            raise QueueTurnNotAdmissible(
                queue_id,
                "session_not_on_day",
                details={**_day(service_date), "queue_session_id": str(known.id)},
            )
        if is_today and presence == "remote" and session_ended(day_sessions, known, local_time):
            raise QueueTurnNotAdmissible(
                queue_id,
                "session_closed_for_today",
                details={**_day(service_date), "queue_session_id": str(known.id)},
            )
        return known
    if not sessions:
        return None
    if not day_sessions:
        raise QueueTurnNotAdmissible(
            queue_id, "day_closed", details={**_day(service_date), "closure_kind": "no_session"}
        )
    if is_today:
        if presence == "on_site":
            return session_for_arrival(day_sessions, local_time)
        current = session_for_remote_today(day_sessions, local_time)
        if current is None:
            raise QueueTurnNotAdmissible(
                queue_id, "session_closed_for_today", details=_day(service_date)
            )
        return current
    if len(day_sessions) == 1:
        return day_sessions[0]
    raise QueueSessionRequired(
        queue_id,
        service_date,
        tuple(
            {
                "queue_session_id": str(item.id),
                "display_name": item.display_name,
                "starts_at": item.starts_at.strftime("%H:%M"),
            }
            for item in day_sessions
        ),
    )


async def queue_local_now(
    session: AsyncSession, organization_id: UUID, queue_id: UUID
) -> tuple[datetime, str]:
    row = (
        await session.execute(
            text(
                "SELECT clock_timestamp() AT TIME ZONE tz, tz FROM (SELECT "
                "request_engine.service_queue_timezone(:organization_id, :queue_id) AS tz) z"
            ),
            {"organization_id": organization_id, "queue_id": queue_id},
        )
    ).one()
    return cast(datetime, row[0]), cast(str, row[1])


async def day_hours(
    session: AsyncSession, organization_id: UUID, queue_id: UUID, service_date: date
) -> DayHours:
    """The queue location's opening and closing on ``service_date``."""

    row = (
        await session.execute(
            text(
                """
                SELECT min(h.local_start) FILTER (WHERE h.weekday = :weekday
                           AND (h.valid_from IS NULL OR h.valid_from <= :service_date)
                           AND (h.valid_until IS NULL OR h.valid_until >= :service_date)),
                       max(h.local_end) FILTER (WHERE h.weekday = :weekday
                           AND (h.valid_from IS NULL OR h.valid_from <= :service_date)
                           AND (h.valid_until IS NULL OR h.valid_until >= :service_date)),
                       count(h.id) > 0
                  FROM request_engine.service_queues q
                  LEFT JOIN request_engine.location_operational_hours h
                    ON h.organization_id = q.organization_id AND h.location_id = q.location_id
                   AND h.active
                 WHERE q.organization_id = :organization_id AND q.id = :queue_id
                """
            ),
            {
                "organization_id": organization_id,
                "queue_id": queue_id,
                "weekday": service_date.isoweekday() - 1,
                "service_date": service_date,
            },
        )
    ).one()
    return DayHours(
        opens=cast(time | None, row[0]),
        closes=cast(time | None, row[1]),
        location_has_hours=bool(row[2]),
    )


def session_window(
    plan_date: date,
    timezone: str,
    hours: DayHours,
    day_sessions: tuple[QueueSession, ...],
    chosen: QueueSession | None,
) -> tuple[datetime, datetime]:
    """The local window the turn's consultation runs in, as instants."""

    if chosen is not None:
        start, end = chosen.starts_at, effective_end(day_sessions, chosen)
        if end == END_OF_DAY and hours.closes is not None and hours.closes > start:
            end = hours.closes
    else:
        start = hours.opens or time(0, 0)
        end = hours.closes or END_OF_DAY
    zone = ZoneInfo(timezone)
    start_at = datetime.combine(plan_date, start, tzinfo=zone)
    end_at = (
        datetime.combine(plan_date + timedelta(days=1), time(0, 0), tzinfo=zone)
        if end == END_OF_DAY
        else datetime.combine(plan_date, end, tzinfo=zone)
    )
    return start_at, end_at


async def require_day_open(
    session: AsyncSession, organization_id: UUID, queue_id: UUID, plan: TurnDayPlan
) -> None:
    hours = await day_hours(session, organization_id, queue_id, plan.service_date)
    if hours.location_has_hours and hours.opens is None:
        raise QueueTurnNotAdmissible(
            queue_id,
            "day_closed",
            details={**_day(plan.service_date), "closure_kind": "no_hours"},
        )
    start_at, end_at = session_window(
        plan.service_date, plan.timezone, hours, plan.day_sessions, plan.session
    )
    closure = await covering_closure(session, organization_id, queue_id, start_at, end_at)
    if closure is not None:
        raise QueueTurnNotAdmissible(
            queue_id, "day_closed", details={**_day(plan.service_date), "closure_kind": closure}
        )


async def covering_closure(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    start_at: datetime,
    end_at: datetime,
) -> str | None:
    """``location_closed`` / ``resource_unavailable`` when an active exception covers the
    whole window (a partial one is a late start, not a closed day)."""

    row = (
        await session.execute(
            text(
                """
                SELECT
                  EXISTS (
                    SELECT 1 FROM request_engine.service_queues q
                      JOIN request_engine.location_hours_exceptions x
                        ON x.organization_id = q.organization_id
                       AND x.location_id = q.location_id
                     WHERE q.organization_id = :organization_id AND q.id = :queue_id
                       AND x.active AND x.exception_kind = 'unavailable'
                       AND x.during @> tstzrange(:start_at, :end_at, '[)')
                  ),
                  EXISTS (
                    SELECT 1 FROM request_engine.service_queues q
                      JOIN request_engine.resource_location_assignments a
                        ON a.organization_id = q.organization_id AND a.resource_id = q.resource_id
                      JOIN request_engine.resource_location_schedule_exceptions x
                        ON x.organization_id = a.organization_id
                       AND x.resource_location_assignment_id = a.id
                     WHERE q.organization_id = :organization_id AND q.id = :queue_id
                       AND x.active AND x.exception_kind = 'unavailable'
                       AND x.during @> tstzrange(:start_at, :end_at, '[)')
                  )
                """
            ),
            {
                "organization_id": organization_id,
                "queue_id": queue_id,
                "start_at": start_at,
                "end_at": end_at,
            },
        )
    ).one()
    if row[0]:
        return "location_closed"
    if row[1]:
        return "resource_unavailable"
    return None


async def require_remote_turn_admissible(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    plan: TurnDayPlan,
    policy: QueueTurnPolicy,
    sender: InboundContact | None,
    by_desk: bool,
) -> None:
    if not policy.remote_tickets and not by_desk:
        raise QueueTurnNotAdmissible(queue_id, "remote_turns_disabled")
    if plan.is_today and not by_desk:
        await _require_open_now(session, organization_id, queue_id, policy, plan)
    counts = (
        await session.execute(
            text(
                """
                SELECT count(*) FILTER (WHERE status <> 'cancelled') AS issued,
                       count(*) FILTER (WHERE status <> 'cancelled'
                                          AND joined_presence = 'remote') AS remote,
                       count(*) FILTER (WHERE status <> 'cancelled'
                                          AND queue_session_id = :session_id) AS session_issued,
                       count(*) FILTER (WHERE status <> 'cancelled'
                                          AND queue_session_id = :session_id
                                          AND joined_presence = 'remote') AS session_remote
                  FROM request_engine.queue_entries
                 WHERE organization_id = :organization_id AND service_queue_id = :queue_id
                   AND service_date = :service_date
                """
            ),
            {
                "organization_id": organization_id,
                "queue_id": queue_id,
                "service_date": plan.service_date,
                "session_id": plan.session_id,
            },
        )
    ).one()
    day = _day(plan.service_date)
    if policy.daily_cap is not None and int(counts[0]) >= policy.daily_cap:
        raise QueueTurnNotAdmissible(
            queue_id, "daily_cap_reached", details={**day, "cap": policy.daily_cap}
        )
    remote_cap = policy.remote_cap()
    if remote_cap is not None and int(counts[1]) >= remote_cap:
        raise QueueTurnNotAdmissible(
            queue_id, "remote_cap_reached", details={**day, "cap": remote_cap}
        )
    chosen = plan.session
    if chosen is not None and chosen.turn_cap is not None:
        session_details = {**day, "queue_session_id": str(chosen.id), "cap": chosen.turn_cap}
        if int(counts[2]) >= chosen.turn_cap:
            raise QueueTurnNotAdmissible(queue_id, "session_cap_reached", details=session_details)
        session_remote_cap = (chosen.turn_cap * (100 - policy.on_site_reserved_percent)) // 100
        if int(counts[3]) >= session_remote_cap:
            raise QueueTurnNotAdmissible(
                queue_id,
                "remote_cap_reached",
                details={**session_details, "cap": session_remote_cap},
            )
    if sender is not None:
        taken = (
            await session.execute(
                text(
                    """
                    SELECT count(*)
                      FROM request_engine.queue_entries e
                      JOIN request_engine.party_contact_points cp
                        ON cp.organization_id = e.organization_id
                       AND cp.id = e.joined_contact_point_id
                     WHERE e.organization_id = :organization_id
                       AND e.service_date = :service_date AND e.status <> 'cancelled'
                       AND cp.channel = :channel AND cp.normalized_value = :value
                    """
                ),
                {
                    "organization_id": organization_id,
                    "service_date": plan.service_date,
                    "channel": sender.channel,
                    "value": sender.normalized_value,
                },
            )
        ).scalar_one()
        if int(taken) >= policy.max_tickets_per_contact_per_day:
            raise QueueTurnNotAdmissible(
                queue_id,
                "contact_ticket_cap_reached",
                details={**day, "cap": policy.max_tickets_per_contact_per_day},
            )


async def _require_open_now(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    policy: QueueTurnPolicy,
    plan: TurnDayPlan,
) -> None:
    hours = await day_hours(session, organization_id, queue_id, plan.service_date)
    local_now = plan.local_now.time()
    chosen = plan.session
    open_at = (
        (chosen.remote_opens_at if chosen is not None else None)
        or policy.remote_open_at
        or hours.opens
    )
    if open_at is not None and local_now < open_at:
        raise QueueTurnNotAdmissible(
            queue_id, "remote_turns_not_open_yet", opens_at=open_at.strftime("%H:%M")
        )
    if chosen is None and hours.closes is not None and local_now >= hours.closes:
        raise QueueTurnNotAdmissible(queue_id, "remote_turns_closed_for_today")
