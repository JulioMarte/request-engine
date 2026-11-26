"""Which turn notices are due now for one queue (design ``fila`` §3.4).

Evaluated after every call, arrival, admission or exit (outbox) and every minute by the
worker's queue-day stream. Read-only except for nothing: the range a notice tells is
logged only after Communications actually creates it (``record_told``).

* ``queue_called``: the turn was called in the last 15 minutes. A turn the desk returned
  to waiting (``queue_entry_return_to_waiting``) is not «called» any more; when it is
  called again it is told again, once per call (dedupe token ``call-{returns + 1}``; a
  turn never returned keeps the original per-purpose key).
* ``queue_turn_next``: nobody ahead and the professional already started.
* ``queue_turn_approaching`` (remote turns): at most ``approaching_ahead_present`` people
  ahead once the professional started, or the likely call within the policy's lead (60 min)
  or the client's own arrival lead, whichever is longer (2026-11-17).
* ``queue_turn_next`` and ``queue_turn_approaching`` wait until a call moved the line or 5
  minutes passed since the turn was taken (the conversation just told the same facts).
* ``queue_turn_window_changed`` (remote, before «ya casi»): the likely call moved at least
  max(20 min, 25 % of the time left) from the last range told; 2 per turn.
* ``queue_doctor_delayed``: nobody called yet at opening + max(20 min, usual lateness +
  15 min) (and less than 4 h after opening); a generic text, never a private reason.
* ``queue_day_cancelled``: the location is closed now by an active unavailable exception.
* ``queue_hold_return`` (F7g): a turn set aside because the client stepped out
  (``until_customer_initiates`` or ``until_time`` hold) would be within
  ``approaching_ahead_present`` of the head if released, once a call moved the line or 5
  minutes passed since the hold: «ya casi te toca; cuando vuelvas escríbeme "ya volví"».
  Once per hold (dedupe token = hold id); not counted against the per-turn cap. While a
  turn is set aside it gets no «es el próximo» / «ya casi» / range notices.
* ADR 0030 (``turn_notice_later``): ``queue_session_delayed`` once per reported delay
  for every waiting turn of that day and session taken before the report (today and
  later days; it replaces the generic ``queue_doctor_delayed``), and
  ``queue_turn_day_before`` («mañana es el número 12… ¿viene?») for tomorrow's turns
  from the policy's ``day_before_notice_at``. With sessions, «van por el …» and the
  professional's start are the turn's own session's.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.turn_day_start import TurnDayStart, TurnDayStarts
from request_engine.modules.queue.adapters.db.turn_estimate_log import (
    last_told_likely,
    log_estimate,
)
from request_engine.modules.queue.adapters.db.turn_estimate_source import (
    QueueDayFacts,
    estimate_for_entry,
    queue_day_facts,
)
from request_engine.modules.queue.adapters.db.turn_notice_later import later_day_notices
from request_engine.modules.queue.adapters.db.turn_order import (
    ahead_of,
    load_turn_order,
    now_serving_number,
    queue_service_day,
)
from request_engine.modules.queue.adapters.db.turn_policy_store import load_turn_policy
from request_engine.modules.queue.contracts.turn_notices import TurnNotice
from request_engine.modules.queue.contracts.turns import TurnEstimate, TurnsAhead
from request_engine.modules.queue.domain.display import ticket_code
from request_engine.modules.queue.domain.turn_policy import QueueTurnPolicy
from request_engine.platform.db.session import SessionFactory, tenant_transaction

CALLED_RECENTLY = timedelta(minutes=15)
DELAY_MIN = timedelta(minutes=20)
DELAY_OVER_USUAL = timedelta(minutes=15)
DELAY_WINDOW = timedelta(hours=4)
WINDOW_CHANGE_MIN = timedelta(minutes=20)
JUST_JOINED = timedelta(minutes=5)


class PostgresTurnNoticeReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def due_notices(self, organization_id: UUID, queue_id: UUID) -> tuple[TurnNotice, ...]:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            return await due_turn_notices(session, organization_id, queue_id)

    async def record_told(self, notice: TurnNotice) -> None:
        if notice.estimate is None or notice.ahead is None:
            return
        async with tenant_transaction(self._session_factory, notice.organization_id) as session:
            await log_estimate(
                session,
                organization_id=notice.organization_id,
                queue_id=UUID(cast(str, notice.render_context["queue_id"])),
                queue_entry_id=notice.queue_entry_id,
                ahead=notice.ahead,
                estimate=notice.estimate,
                issued_via="notice",
            )


async def due_turn_notices(
    session: AsyncSession, organization_id: UUID, queue_id: UUID
) -> tuple[TurnNotice, ...]:
    queue = (
        (
            await session.execute(
                text(
                    """
                    SELECT q.display_name, q.location_id, q.active, q.display_code,
                           l.display_name AS location
                      FROM request_engine.service_queues q
                      LEFT JOIN request_engine.locations l
                        ON l.organization_id = q.organization_id AND l.id = q.location_id
                     WHERE q.organization_id = :organization_id AND q.id = :queue_id
                    """
                ),
                {"organization_id": organization_id, "queue_id": queue_id},
            )
        )
        .mappings()
        .first()
    )
    if queue is None or queue["active"] is not True:
        return ()
    today = await queue_service_day(session, organization_id, queue_id)
    policy = (await load_turn_policy(session, organization_id, queue_id)).policy
    facts = await queue_day_facts(
        session, organization_id=organization_id, queue_id=queue_id, service_date=today
    )
    rows = (
        (
            await session.execute(
                text(
                    """
                    SELECT id, subject_party_id, status, ticket_number, arrived_at, called_at,
                           arrival_lead_minutes, admitted_at, queue_session_id
                      FROM request_engine.queue_entries
                     WHERE organization_id = :organization_id AND service_queue_id = :queue_id
                       AND service_date = :today AND status IN ('waiting', 'called')
                     ORDER BY admitted_at, id
                    """
                ),
                {"organization_id": organization_id, "queue_id": queue_id, "today": today},
            )
        )
        .mappings()
        .all()
    )
    serving = await now_serving_number(
        session, organization_id=organization_id, queue_id=queue_id, service_date=today
    )
    base: dict[str, object] = {
        "queue_id": str(queue_id),
        "queue_display_name": cast(str, queue["display_name"]),
        "location_name": cast(str | None, queue["location"]),
        "timezone": facts.timezone,
        "service_date": today.isoformat(),
        "now_serving_number": serving,
        # Waiting-room screen: the queue's letter(s); «B7» is display_code + number.
        "display_code": cast(str | None, queue["display_code"]),
        # «le escribimos cuando falten 2»: the count «ya casi» is sent at (policy).
        "approaching_ahead": policy.approaching_ahead_present,
        "approaching_lead_minutes": policy.approaching_lead_minutes,
    }
    # ADR 0030: reported delays (today and later days) and the day-before question.
    later = await later_day_notices(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        today=today,
        policy=policy,
        facts=facts,
        base=base,
    )
    if not rows:
        return later
    starts = TurnDayStarts(session, organization_id, queue_id, facts.timezone)
    serving_by_session: dict[UUID | None, int | None] = {None: serving}
    closure = await _location_closed_now(session, organization_id, queue["location_id"])
    order = await load_turn_order(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        service_date=today,
        policy=policy,
    )
    holds = await _active_holds(session, organization_id, queue_id, today)
    returns = await _return_counts(session, organization_id, queue_id, today)
    notices: list[TurnNotice] = []
    for row in rows:
        entry_id = cast(UUID, row["id"])
        session_id = cast(UUID | None, row["queue_session_id"])
        if session_id not in serving_by_session:
            serving_by_session[session_id] = await now_serving_number(
                session,
                organization_id=organization_id,
                queue_id=queue_id,
                service_date=today,
                queue_session_id=session_id,
            )
        start = await starts.get(today, session_id)
        # The session's own start (ADR 0030); an explicit delay is told on its own.
        entry_facts = (
            replace(facts, opening_today=start.planned_start_at)
            if session_id is not None and start.planned_start_at is not None
            else facts
        )
        context: dict[str, object] = {
            **base,
            "now_serving_number": serving_by_session[session_id],
            "queue_entry_id": str(entry_id),
            "ticket_number": int(row["ticket_number"]),
            "ticket_code": ticket_code(
                cast(str | None, queue["display_code"]), int(row["ticket_number"])
            ),
            "present": row["arrived_at"] is not None,
        }

        notice = _EntryNotices(
            organization_id=organization_id,
            entry_id=entry_id,
            subject_party_id=cast(UUID, row["subject_party_id"]),
            context=context,
            max_auto=policy.max_auto_notices_per_ticket,
            now=facts.now,
        ).make
        if closure is not None:
            notices.append(
                notice(
                    "queue_day_cancelled",
                    timedelta(hours=12),
                    {"closure_kind": "location_closed", "patient_reason": None, **closure},
                )
            )
            continue
        if row["status"] == "called":
            called_at = cast(datetime, row["called_at"])
            if facts.now - called_at <= CALLED_RECENTLY:
                called = notice("queue_called", timedelta(minutes=30), {})
                if returns.get(entry_id):
                    called = replace(called, dedupe_token=f"call-{returns[entry_id] + 1}")
                notices.append(called)
            continue
        ahead_counts = ahead_of(order, entry_id)
        ahead = TurnsAhead(
            total=ahead_counts.total, on_site=ahead_counts.on_site, remote=ahead_counts.remote
        )
        context["ahead_total"] = ahead.total
        context["ahead_on_site"] = ahead.on_site
        delayed = None if start.delayed else _doctor_delayed(entry_facts)
        if delayed is not None:
            notices.append(notice("queue_doctor_delayed", timedelta(hours=2), delayed))
        hold = holds.get(entry_id)
        if hold is not None:
            returning = _hold_return(facts, policy, ahead, hold, notice)
            if returning is not None:
                notices.append(returning)
            continue
        settled = _line_moved_since_answer(facts, cast(datetime, row["admitted_at"]))
        if facts.first_call_today is not None and ahead.total == 0 and settled:
            notices.append(notice("queue_turn_next", timedelta(hours=1), {}))
        if row["arrived_at"] is None:
            notices.extend(
                await _remote_notices(
                    session,
                    organization_id=organization_id,
                    queue_id=queue_id,
                    facts=facts,
                    policy=policy,
                    ahead=ahead,
                    lead_minutes=cast(int | None, row["arrival_lead_minutes"]),
                    admitted_at=cast(datetime, row["admitted_at"]),
                    entry_id=entry_id,
                    service_date=today,
                    make=notice,
                    start=start,
                )
            )
    return tuple(notices) + later


async def _remote_notices(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    facts: QueueDayFacts,
    policy: QueueTurnPolicy,
    ahead: TurnsAhead,
    lead_minutes: int | None,
    admitted_at: datetime,
    entry_id: UUID,
    service_date: date,
    make: Callable[..., TurnNotice],
    start: TurnDayStart | None = None,
) -> list[TurnNotice]:
    estimate = await estimate_for_entry(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        service_date=service_date,
        ahead=ahead,
        policy=policy,
        start=start,
        entry_id=entry_id,
    )
    build = make
    times: dict[str, object] = {
        "earliest_at": _iso(estimate.earliest_at),
        "latest_at": _iso(estimate.latest_at),
        "likely_at": _iso(estimate.likely_at),
        "recommended_arrival_at": _iso(estimate.recommended_arrival_at),
        "estimate_basis": estimate.basis,
    }
    # The owner's lead (one hour by default, 2026-11-17) is the least; a patient who said they
    # take longer to arrive is told earlier.
    lead = timedelta(minutes=max(lead_minutes or 0, policy.approaching_lead_minutes))
    started = facts.first_call_today is not None
    likely = estimate.likely_at
    if not _line_moved_since_answer(facts, admitted_at):
        return []
    if (started and ahead.total <= policy.approaching_ahead_present) or (
        likely is not None and likely - facts.now <= lead
    ):
        return [
            build(
                "queue_turn_approaching",
                timedelta(minutes=90),
                times,
                estimate=estimate,
                ahead=ahead,
            )
        ]
    told = await last_told_likely(session, organization_id, entry_id)
    if told is None or likely is None:
        return []
    remaining = max(told - facts.now, timedelta(0))
    if abs(likely - told) < max(WINDOW_CHANGE_MIN, remaining * 0.25):
        return []
    return [
        build(
            "queue_turn_window_changed",
            timedelta(hours=1),
            {
                **times,
                "previous_likely_at": told.isoformat(),
                "direction": "later" if likely > told else "earlier",
            },
            max_per_purpose=2,
            unless_sent="queue_turn_approaching",
            estimate=estimate,
            ahead=ahead,
        )
    ]


@dataclass(frozen=True, slots=True)
class _ActiveHold:
    hold_id: UUID
    kind: str
    until_at: datetime | None
    created_at: datetime


_STEP_OUT_KINDS = frozenset({"until_customer_initiates", "until_time"})


async def _active_holds(
    session: AsyncSession, organization_id: UUID, queue_id: UUID, service_date: date
) -> dict[UUID, _ActiveHold]:
    rows = (
        await session.execute(
            text(
                """
                SELECT h.queue_entry_id, h.id, h.condition_kind, h.until_at, h.created_at
                  FROM request_engine.queue_entry_recall_holds h
                  JOIN request_engine.queue_entries e
                    ON e.organization_id = h.organization_id AND e.id = h.queue_entry_id
                 WHERE h.organization_id = :organization_id
                   AND e.service_queue_id = :queue_id AND e.service_date = :service_date
                   AND e.status = 'waiting' AND h.released_at IS NULL
                   AND (h.condition_kind <> 'until_time' OR h.until_at > clock_timestamp())
                """
            ),
            {
                "organization_id": organization_id,
                "queue_id": queue_id,
                "service_date": service_date,
            },
        )
    ).all()
    return {
        cast(UUID, row[0]): _ActiveHold(
            hold_id=cast(UUID, row[1]),
            kind=cast(str, row[2]),
            until_at=cast(datetime | None, row[3]),
            created_at=cast(datetime, row[4]),
        )
        for row in rows
    }


async def _return_counts(
    session: AsyncSession, organization_id: UUID, queue_id: UUID, service_date: date
) -> dict[UUID, int]:
    rows = (
        await session.execute(
            text(
                """
                SELECT r.queue_entry_id, count(*)
                  FROM request_engine.queue_entry_returns r
                  JOIN request_engine.queue_entries e
                    ON e.organization_id = r.organization_id AND e.id = r.queue_entry_id
                 WHERE r.organization_id = :organization_id
                   AND e.service_queue_id = :queue_id AND e.service_date = :service_date
                 GROUP BY r.queue_entry_id
                """
            ),
            {
                "organization_id": organization_id,
                "queue_id": queue_id,
                "service_date": service_date,
            },
        )
    ).all()
    return {cast(UUID, row[0]): int(row[1]) for row in rows}


def _hold_return(
    facts: QueueDayFacts,
    policy: QueueTurnPolicy,
    ahead: TurnsAhead,
    hold: _ActiveHold,
    make: Callable[..., TurnNotice],
) -> TurnNotice | None:
    """«Ya casi te toca» for a client who stepped out (once per hold)."""

    if hold.kind not in _STEP_OUT_KINDS or ahead.total > policy.approaching_ahead_present:
        return None
    if not _line_moved_since_answer(facts, hold.created_at):
        return None
    notice = make(
        "queue_hold_return",
        timedelta(minutes=90),
        {
            "recall_hold_id": str(hold.hold_id),
            "hold_kind": hold.kind,
            "hold_until_at": _iso(hold.until_at),
            "return_phrase": "ya volví",
        },
    )
    return replace(notice, dedupe_token=str(hold.hold_id))


@dataclass(frozen=True, slots=True)
class _EntryNotices:
    organization_id: UUID
    entry_id: UUID
    subject_party_id: UUID
    context: dict[str, object]
    max_auto: int
    now: datetime

    def make(
        self,
        purpose: str,
        expires_in: timedelta,
        extra: dict[str, object],
        *,
        max_per_purpose: int = 1,
        unless_sent: str | None = None,
        estimate: TurnEstimate | None = None,
        ahead: TurnsAhead | None = None,
    ) -> TurnNotice:
        return TurnNotice(
            organization_id=self.organization_id,
            queue_entry_id=self.entry_id,
            recipient_party_id=self.subject_party_id,
            purpose=purpose,
            max_per_purpose=max_per_purpose,
            max_auto_per_turn=self.max_auto,
            render_context={**self.context, **extra},
            expires_at=self.now + expires_in,
            unless_sent=unless_sent,
            estimate=estimate,
            ahead=ahead,
        )


def _line_moved_since_answer(facts: QueueDayFacts, admitted_at: datetime) -> bool:
    """A turn just taken was answered in the conversation with the same facts: «es el
    próximo» / «ya casi» only after a call moved the line or JUST_JOINED passed (live check
    2026-11-11: both arrived seconds after the agent's own answer)."""

    if facts.now - admitted_at >= JUST_JOINED:
        return True
    return facts.last_call_today is not None and facts.last_call_today > admitted_at


def _doctor_delayed(facts: QueueDayFacts) -> dict[str, object] | None:
    if facts.first_call_today is not None or facts.opening_today is None:
        return None
    usual = facts.usual_lateness + DELAY_OVER_USUAL if facts.usual_lateness else DELAY_MIN
    threshold = facts.opening_today + max(DELAY_MIN, usual)
    if not threshold <= facts.now < facts.opening_today + DELAY_WINDOW:
        return None
    return {
        "reason": "not_started",
        "opening_at": facts.opening_today.isoformat(),
        "doctor_usual_start": facts.usual_start,
    }


async def _location_closed_now(
    session: AsyncSession, organization_id: UUID, location_id: object
) -> dict[str, object] | None:
    if location_id is None:
        return None
    row = (
        await session.execute(
            text(
                """
                SELECT lower(during), upper(during)
                  FROM request_engine.location_hours_exceptions
                 WHERE organization_id = :organization_id AND location_id = :location_id
                   AND active AND exception_kind = 'unavailable'
                   AND during @> clock_timestamp()
                 ORDER BY lower(during) LIMIT 1
                """
            ),
            {"organization_id": organization_id, "location_id": location_id},
        )
    ).first()
    if row is None:
        return None
    return {
        "closure_start_at": cast(datetime, row[0]).isoformat(),
        "closure_end_at": cast(datetime, row[1]).isoformat(),
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None
