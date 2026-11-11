"""Which turn notices are due now for one queue (design ``fila`` §3.4).

Evaluated after every call, arrival, admission or exit (outbox) and every minute by the
worker's queue-day stream. Read-only except for nothing: the range a notice tells is
logged only after Communications actually creates it (``record_told``).

* ``queue_called``: the turn was called in the last 15 minutes.
* ``queue_turn_next``: nobody ahead and the professional already started.
* ``queue_turn_approaching`` (remote turns): at most ``approaching_ahead_present`` people
  ahead once the professional started, or the likely call within the client's own
  arrival lead (else the policy's, 45 min).
* ``queue_turn_next`` and ``queue_turn_approaching`` wait until a call moved the line or 5
  minutes passed since the turn was taken (the conversation just told the same facts).
* ``queue_turn_window_changed`` (remote, before «ya casi»): the likely call moved at least
  max(20 min, 25 % of the time left) from the last range told; 2 per turn.
* ``queue_doctor_delayed``: nobody called yet at opening + max(20 min, usual lateness +
  15 min) (and less than 4 h after opening); a generic text, never a private reason.
* ``queue_day_cancelled``: the location is closed now by an active unavailable exception.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.turn_estimate_log import (
    last_told_likely,
    log_estimate,
)
from request_engine.modules.queue.adapters.db.turn_estimate_source import (
    QueueDayFacts,
    estimate_for_entry,
    queue_day_facts,
)
from request_engine.modules.queue.adapters.db.turn_order import (
    entries_ahead,
    now_serving_number,
    queue_service_day,
)
from request_engine.modules.queue.adapters.db.turn_policy_store import load_turn_policy
from request_engine.modules.queue.contracts.turn_notices import TurnNotice
from request_engine.modules.queue.contracts.turns import TurnEstimate, TurnsAhead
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
                    SELECT q.display_name, q.location_id, q.active, l.display_name AS location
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
                           arrival_lead_minutes, admitted_at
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
    if not rows:
        return ()
    serving = await now_serving_number(
        session, organization_id=organization_id, queue_id=queue_id, service_date=today
    )
    base = {
        "queue_id": str(queue_id),
        "queue_display_name": cast(str, queue["display_name"]),
        "location_name": cast(str | None, queue["location"]),
        "timezone": facts.timezone,
        "service_date": today.isoformat(),
        "now_serving_number": serving,
    }
    closure = await _location_closed_now(session, organization_id, queue["location_id"])
    notices: list[TurnNotice] = []
    for row in rows:
        entry_id = cast(UUID, row["id"])
        context: dict[str, object] = {
            **base,
            "queue_entry_id": str(entry_id),
            "ticket_number": int(row["ticket_number"]),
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
                notices.append(notice("queue_called", timedelta(minutes=30), {}))
            continue
        ahead_counts = await entries_ahead(
            session,
            organization_id=organization_id,
            queue_id=queue_id,
            service_date=today,
            entry_id=entry_id,
            policy=policy,
        )
        ahead = TurnsAhead(
            total=ahead_counts.total, on_site=ahead_counts.on_site, remote=ahead_counts.remote
        )
        context["ahead_total"] = ahead.total
        context["ahead_on_site"] = ahead.on_site
        delayed = _doctor_delayed(facts)
        if delayed is not None:
            notices.append(notice("queue_doctor_delayed", timedelta(hours=2), delayed))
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
                )
            )
    return tuple(notices)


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
) -> list[TurnNotice]:
    estimate = await estimate_for_entry(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        service_date=service_date,
        ahead=ahead,
        policy=policy,
    )
    build = make
    times: dict[str, object] = {
        "earliest_at": _iso(estimate.earliest_at),
        "latest_at": _iso(estimate.latest_at),
        "likely_at": _iso(estimate.likely_at),
        "recommended_arrival_at": _iso(estimate.recommended_arrival_at),
        "estimate_basis": estimate.basis,
    }
    lead = timedelta(minutes=lead_minutes or policy.approaching_lead_minutes)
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
