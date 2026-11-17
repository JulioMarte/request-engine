"""Facts the estimator v2 reads from PostgreSQL (one queue = one professional's line).

* pace: intervals between consecutive calls of the queue in the last 60 days (at most
  200, newest first), only when the later patient was present before the earlier call
  and the earlier call was not a no-show; 60 s <= interval <= 90 min (a longer gap with
  people waiting is a pause - lunch, an absence - not the pace);
* prior: the owner's rough minutes per patient (policy ``minutes_per_patient``,
  2026-11-17), else the configured duration of the queue's service (latest version), else
  the median configured duration of today's waiting services;
* professional's usual lateness: median over the last 60 days, same weekday, of first
  call - opening of the location that day (at least 3 days);
* remote no-show rate: remote turns of the last 60 days closed as no-show;
* today: opening, first and last call.

Advisory only: nothing here changes the order, the policy or any owner fact.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.queue_session_store import load_sessions
from request_engine.modules.queue.adapters.db.turn_day_start import (
    TurnDayStart,
    TurnDayStarts,
    turn_day_start,
)
from request_engine.modules.queue.adapters.db.turn_estimate_log import recent_coverage
from request_engine.modules.queue.adapters.db.turn_order import (
    EntriesAhead,
    OrderedTurn,
    ahead_of,
    load_turn_order,
    session_ahead_of,
)
from request_engine.modules.queue.contracts.turns import TurnEstimate, TurnsAhead
from request_engine.modules.queue.domain.turn_estimate import (
    DayInputs,
    Pace,
    PaceInputs,
    estimate_range,
    later_session_floor,
    learn_pace,
    remote_no_show_rate,
    usual_start_label,
    widen_for_coverage,
)
from request_engine.modules.queue.domain.turn_policy import QueueTurnPolicy

_PACE = text(
    """
    WITH calls AS (
        SELECT e.called_at, e.arrived_at,
               lag(e.called_at) OVER w AS previous_called_at,
               lag(e.status) OVER w AS previous_status
          FROM request_engine.queue_entries e
         WHERE e.organization_id = :organization_id AND e.service_queue_id = :queue_id
           AND e.called_at IS NOT NULL AND e.service_date >= :since
        WINDOW w AS (PARTITION BY e.service_date ORDER BY e.called_at, e.id)
    )
    SELECT extract(epoch FROM called_at - previous_called_at)::float8 AS delta
      FROM calls
     WHERE previous_called_at IS NOT NULL
       AND previous_status <> 'no_show'
       AND arrived_at IS NOT NULL AND arrived_at <= previous_called_at
       AND called_at - previous_called_at BETWEEN interval '60 seconds' AND interval '90 minutes'
     ORDER BY called_at DESC
     LIMIT 200
    """
)

_PRIOR = text(
    """
    SELECT COALESCE(
        (SELECT v.duration_minutes
           FROM request_engine.service_queues q
           JOIN request_engine.offering_versions v
             ON v.organization_id = q.organization_id AND v.offering_id = q.offering_id
          WHERE q.organization_id = :organization_id AND q.id = :queue_id
          ORDER BY v.version DESC LIMIT 1),
        (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY v.duration_minutes)
           FROM request_engine.queue_entries e
           JOIN LATERAL (
               SELECT duration_minutes FROM request_engine.offering_versions ov
                WHERE ov.organization_id = e.organization_id AND ov.offering_id = e.offering_id
                ORDER BY ov.version DESC LIMIT 1
           ) v ON TRUE
          WHERE e.organization_id = :organization_id AND e.service_queue_id = :queue_id
            AND e.service_date = :service_date AND e.status = 'waiting')
    )::float8
    """
)

_DAY = text(
    """
    WITH clock AS (
        SELECT clock_timestamp() AS now,
               request_engine.service_queue_timezone(:organization_id, :queue_id) AS tz
    ), hours AS (
        SELECT h.weekday, min(h.local_start) AS opens
          FROM request_engine.service_queues q
          JOIN request_engine.location_operational_hours h
            ON h.organization_id = q.organization_id AND h.location_id = q.location_id
         WHERE q.organization_id = :organization_id AND q.id = :queue_id AND h.active
         GROUP BY h.weekday
    ), firsts AS (
        SELECT e.service_date, min(e.called_at) AS first_call
          FROM request_engine.queue_entries e
         WHERE e.organization_id = :organization_id AND e.service_queue_id = :queue_id
           AND e.called_at IS NOT NULL AND e.service_date >= :since
           AND e.service_date < :service_date
           AND extract(isodow FROM e.service_date)::int = extract(isodow FROM :service_date)::int
         GROUP BY e.service_date
    )
    SELECT clock.now, clock.tz,
           (SELECT opens FROM hours
             WHERE weekday = extract(isodow FROM :service_date)::int - 1) AS opens,
           (SELECT min(called_at) FROM request_engine.queue_entries
             WHERE organization_id = :organization_id AND service_queue_id = :queue_id
               AND service_date = :service_date AND called_at IS NOT NULL) AS first_call,
           (SELECT max(called_at) FROM request_engine.queue_entries
             WHERE organization_id = :organization_id AND service_queue_id = :queue_id
               AND service_date = :service_date AND called_at IS NOT NULL) AS last_call,
           (SELECT count(*) FROM firsts f JOIN hours h
              ON h.weekday = extract(isodow FROM f.service_date)::int - 1) AS lateness_days,
           (SELECT percentile_cont(0.5) WITHIN GROUP (
                       ORDER BY extract(epoch FROM (f.first_call AT TIME ZONE clock.tz)
                                               - (f.service_date + h.opens)))
              FROM firsts f JOIN hours h
                ON h.weekday = extract(isodow FROM f.service_date)::int - 1)::float8
               AS lateness_seconds,
           (SELECT count(*) FILTER (WHERE status = 'no_show')
              FROM request_engine.queue_entries
             WHERE organization_id = :organization_id AND service_queue_id = :queue_id
               AND joined_presence = 'remote' AND service_date >= :since
               AND service_date < :service_date) AS remote_no_shows,
           (SELECT count(*) FROM request_engine.queue_entries
             WHERE organization_id = :organization_id AND service_queue_id = :queue_id
               AND joined_presence = 'remote' AND service_date >= :since
               AND service_date < :service_date
               AND status IN ('completed', 'no_show', 'cancelled')) AS remote_closed
      FROM clock
    """
)

MIN_LATENESS_DAYS = 3


@dataclass(frozen=True, slots=True)
class _EstimatorFacts:
    pace: Pace
    now: datetime
    timezone: str
    opens: time | None
    opening_today: datetime | None
    lateness: timedelta | None
    first_call: datetime | None
    last_call: datetime | None
    p_no_show: float


async def _estimator_facts(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    service_date: date,
    owner_minutes: int | None,
) -> tuple[datetime, _EstimatorFacts | None]:
    """The clock and, when a pace is known, everything one range needs (one read per call)."""

    params = {
        "organization_id": organization_id,
        "queue_id": queue_id,
        "service_date": service_date,
        "since": service_date - timedelta(days=60),
    }
    deltas = tuple(float(row[0]) for row in (await session.execute(_PACE, params)).all())
    # The owner's «más o menos cuánto tarda con cada paciente» (policy) is the starting point
    # when said; else the service's configured duration; else the general average.
    prior = (
        float(owner_minutes)
        if owner_minutes is not None
        else cast(float | None, (await session.execute(_PRIOR, params)).scalar_one())
    )
    pace = learn_pace(PaceInputs(deltas_seconds=deltas, configured_minutes=prior))
    day = (await session.execute(_DAY, params)).mappings().one()
    now = cast(datetime, day["now"])
    if pace is None:
        return now, None
    measured, coverage = await recent_coverage(session, organization_id, queue_id)
    opens = cast(time | None, day["opens"])
    return now, _EstimatorFacts(
        pace=widen_for_coverage(pace, measured=measured, coverage=coverage),
        now=now,
        timezone=cast(str, day["tz"]),
        opens=opens,
        opening_today=_local_instant(service_date, opens, cast(str, day["tz"]), now),
        lateness=(
            timedelta(seconds=float(day["lateness_seconds"]))
            if day["lateness_seconds"] is not None
            and int(day["lateness_days"]) >= MIN_LATENESS_DAYS
            else None
        ),
        first_call=cast(datetime | None, day["first_call"]),
        last_call=cast(datetime | None, day["last_call"]),
        p_no_show=remote_no_show_rate(int(day["remote_no_shows"]), int(day["remote_closed"])),
    )


def _estimate_with(
    facts: _EstimatorFacts,
    *,
    service_date: date,
    ahead: EntriesAhead | TurnsAhead,
    start: TurnDayStart | None,
    first_start: TurnDayStart | None,
    own_ahead: EntriesAhead | None,
    policy: QueueTurnPolicy,
) -> TurnEstimate:
    """One turn's range. ``first_start`` / ``own_ahead`` only for a turn of a later
    session: the whole line starts at the day's first session, and the turn is never
    before its own session's start plus its own session's turns ahead."""

    now = facts.now
    opening_today = facts.opening_today
    lateness = facts.lateness
    day_start = first_start if first_start is not None else start
    if day_start is not None:
        if day_start.start_at is not None:
            opening_today = day_start.start_at.astimezone(now.tzinfo)
        if day_start.reported_start_at is not None:
            lateness = None
    local_today = now.astimezone(ZoneInfo(facts.timezone)).date()
    if service_date > local_today and opening_today is None:
        return TurnEstimate(state="unknown", observed_at=now)
    result = estimate_range(
        pace=facts.pace,
        day=DayInputs(
            now=now,
            opening_today=opening_today,
            first_call_today=facts.first_call,
            last_call_today=facts.last_call,
            usual_lateness=lateness,
        ),
        on_site_ahead=ahead.on_site,
        remote_ahead=ahead.remote,
        p_remote_no_show=facts.p_no_show,
        ahead_present_target=policy.approaching_ahead_present,
    )
    if own_ahead is not None and start is not None and start.start_at is not None:
        result = later_session_floor(
            result,
            pace=facts.pace,
            now=now,
            session_start=start.start_at.astimezone(now.tzinfo),
            on_site_ahead=own_ahead.on_site,
            remote_ahead=own_ahead.remote,
            p_remote_no_show=facts.p_no_show,
            ahead_present_target=policy.approaching_ahead_present,
        )
    return TurnEstimate(
        state=result.state,
        earliest_at=result.earliest_at,
        likely_at=result.likely_at,
        latest_at=result.latest_at,
        recommended_arrival_at=result.recommended_arrival_at,
        basis=facts.pace.basis,
        sample_count=facts.pace.sample_count,
        pace_minutes=round(facts.pace.mu.total_seconds() / 60, 1),
        doctor_started_at=facts.first_call,
        doctor_usual_start=usual_start_label(facts.opens, lateness),
        observed_at=now,
    )


async def estimate_for_entry(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    service_date: date,
    ahead: TurnsAhead,
    policy: QueueTurnPolicy,
    start: TurnDayStart | None = None,
    entry_id: UUID | None = None,
) -> TurnEstimate:
    """``start`` (ADR 0030): the turn's session start and any reported delay replace the
    location's opening; a reported start also replaces the learned usual lateness. A
    later day without any known start gets no range (only «N ahead»).

    A turn of a LATER session (``entry_id`` given): the whole line ahead (the morning
    included) is counted from the day's first session start, and the range is never
    before the turn's own session start plus its own session's turns ahead
    (``later_session_floor``): «la tarde» is served as the line moves, never before 2."""

    now, facts = await _estimator_facts(
        session, organization_id, queue_id, service_date, policy.minutes_per_patient
    )
    if facts is None:
        return TurnEstimate(state="unknown", observed_at=now)
    later = await _later_session_start(
        session, organization_id, queue_id, service_date, start, entry_id, policy
    )
    return _estimate_with(
        facts,
        service_date=service_date,
        ahead=ahead,
        start=start,
        first_start=later[0] if later is not None else None,
        own_ahead=later[1] if later is not None else None,
        policy=policy,
    )


async def line_call_estimates(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    service_date: date,
    order: tuple[OrderedTurn, ...],
    policy: QueueTurnPolicy,
) -> dict[UUID, datetime]:
    """The likely call time of every unheld waiting turn of one day, for the staff board:
    the same ranges the patient is told (one facts read for the whole line)."""

    if not order:
        return {}
    _, facts = await _estimator_facts(
        session, organization_id, queue_id, service_date, policy.minutes_per_patient
    )
    if facts is None:
        return {}
    starts = TurnDayStarts(session, organization_id, queue_id, facts.timezone)
    running = [
        item
        for item in await load_sessions(session, organization_id, queue_id)
        if item.runs_on(service_date)
    ]
    first = min(running, key=lambda item: item.starts_at, default=None)
    first_start = await starts.get(service_date, first.id) if first is not None else None
    estimates: dict[UUID, datetime] = {}
    for turn in order:
        if turn.held:
            continue
        start = await starts.get(service_date, turn.queue_session_id)
        later = (
            first is not None
            and start.session is not None
            and start.session.starts_at > first.starts_at
        )
        estimate = _estimate_with(
            facts,
            service_date=service_date,
            ahead=ahead_of(order, turn.entry_id),
            start=start,
            first_start=first_start if later else None,
            own_ahead=session_ahead_of(order, turn.entry_id) if later else None,
            policy=policy,
        )
        if estimate.likely_at is not None:
            estimates[turn.entry_id] = estimate.likely_at
    return estimates


async def _later_session_start(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    service_date: date,
    start: TurnDayStart | None,
    entry_id: UUID | None,
    policy: QueueTurnPolicy,
) -> tuple[TurnDayStart, EntriesAhead] | None:
    """When the turn is in a session that is not the day's first: the first session's start
    (where the whole line begins) and the turns of the turn's own session ahead of it."""

    if entry_id is None or start is None or start.session is None:
        return None
    running = [
        item
        for item in await load_sessions(session, organization_id, queue_id)
        if item.runs_on(service_date)
    ]
    first = min(running, key=lambda item: item.starts_at, default=None)
    if first is None or first.id == start.session.id or first.starts_at >= start.session.starts_at:
        return None
    first_start = await turn_day_start(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        service_date=service_date,
        queue_session_id=first.id,
    )
    order = await load_turn_order(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        service_date=service_date,
        policy=policy,
    )
    return first_start, session_ahead_of(order, entry_id)


@dataclass(frozen=True, slots=True)
class QueueDayFacts:
    now: datetime
    timezone: str
    opening_today: datetime | None
    first_call_today: datetime | None
    last_call_today: datetime | None
    usual_lateness: timedelta | None
    usual_start: str | None


async def queue_day_facts(
    session: AsyncSession, *, organization_id: UUID, queue_id: UUID, service_date: date
) -> QueueDayFacts:
    """Clock, opening, first call and the professional's usual lateness of the day."""

    params = {
        "organization_id": organization_id,
        "queue_id": queue_id,
        "service_date": service_date,
        "since": service_date - timedelta(days=60),
    }
    day = (await session.execute(_DAY, params)).mappings().one()
    now = cast(datetime, day["now"])
    opens = cast(time | None, day["opens"])
    lateness = (
        timedelta(seconds=float(day["lateness_seconds"]))
        if day["lateness_seconds"] is not None and int(day["lateness_days"]) >= MIN_LATENESS_DAYS
        else None
    )
    return QueueDayFacts(
        now=now,
        timezone=cast(str, day["tz"]),
        opening_today=_local_instant(service_date, opens, cast(str, day["tz"]), now),
        first_call_today=cast(datetime | None, day["first_call"]),
        last_call_today=cast(datetime | None, day["last_call"]),
        usual_lateness=lateness,
        usual_start=usual_start_label(opens, lateness),
    )


def _local_instant(
    service_date: date, local: time | None, tz_name: str, reference: datetime
) -> datetime | None:
    if local is None:
        return None
    instant = datetime.combine(service_date, local, tzinfo=ZoneInfo(tz_name))
    return instant.astimezone(reference.tzinfo)
