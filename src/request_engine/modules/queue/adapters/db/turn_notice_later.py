"""Turn notices that look beyond the live line: delays and the day before (ADR 0030).

* ``queue_session_delayed`` (F6): the desk reported that a session of a day starts later
  (``queue_session_delay_report``). Every waiting turn of that day (today or later) and
  session taken before the report is told once per report (dedupe token = the delay
  id): the new start and how many are ahead. A turn taken after the report was already
  told by the conversation. Not counted against the per-turn cap.
* ``queue_turn_day_before`` (F5): from the policy's ``day_before_notice_at`` (local
  time; ``None`` = off), each waiting turn of tomorrow taken before today: «Mañana es el
  número 12 (tanda de la mañana). La doctora empieza a las 8:00; calculamos que le toca
  entre 10:30 y 11:30. ¿Viene?». Replyable (reply kind ``queue_turn``): a «no» is the
  patient leaving the turn (``queue_leave`` with ``expected_revision``); no answer keeps
  it. Once per turn; not counted against the per-turn cap.

Read-only, like the rest of the notice evaluation.
"""

from datetime import date, datetime, time, timedelta
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.turn_day_start import TurnDayStart, TurnDayStarts
from request_engine.modules.queue.adapters.db.turn_estimate_source import (
    QueueDayFacts,
    estimate_for_entry,
)
from request_engine.modules.queue.adapters.db.turn_order import ahead_of, load_turn_order
from request_engine.modules.queue.contracts.turn_notices import TurnNotice
from request_engine.modules.queue.contracts.turns import TurnsAhead
from request_engine.modules.queue.domain.display import ticket_code
from request_engine.modules.queue.domain.turn_policy import QueueTurnPolicy

DELAYED = "queue_session_delayed"
DAY_BEFORE = "queue_turn_day_before"
# Neither counts against max_auto_notices_per_ticket; each is told once.
_UNCAPPED = 10

_DELAYED_CANDIDATES = text(
    """
    SELECT e.id, e.subject_party_id, e.ticket_number, e.service_date, e.queue_session_id,
           e.admitted_at, e.revision, qs.display_name AS session_display_name
      FROM request_engine.queue_entries e
      LEFT JOIN request_engine.queue_sessions qs
        ON qs.organization_id = e.organization_id AND qs.id = e.queue_session_id
     WHERE e.organization_id = :organization_id AND e.service_queue_id = :queue_id
       AND e.status = 'waiting' AND e.service_date >= :today
       AND EXISTS (
           SELECT 1 FROM request_engine.queue_session_delays d
            WHERE d.organization_id = e.organization_id
              AND d.service_queue_id = e.service_queue_id
              AND d.service_date = e.service_date)
     ORDER BY e.service_date, e.admitted_at, e.id
    """
)

_TOMORROW = text(
    """
    SELECT e.id, e.subject_party_id, e.ticket_number, e.service_date, e.queue_session_id,
           e.admitted_at, e.revision, qs.display_name AS session_display_name
      FROM request_engine.queue_entries e
      LEFT JOIN request_engine.queue_sessions qs
        ON qs.organization_id = e.organization_id AND qs.id = e.queue_session_id
     WHERE e.organization_id = :organization_id AND e.service_queue_id = :queue_id
       AND e.status = 'waiting' AND e.service_date = :tomorrow
       AND (e.admitted_at AT TIME ZONE :tz)::date < :today
     ORDER BY e.admitted_at, e.id
    """
)


async def later_day_notices(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    today: date,
    policy: QueueTurnPolicy,
    facts: QueueDayFacts,
    base: dict[str, object],
) -> tuple[TurnNotice, ...]:
    starts = TurnDayStarts(session, organization_id, queue_id, facts.timezone)
    notices = await _delay_notices(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        today=today,
        policy=policy,
        facts=facts,
        base=base,
        starts=starts,
    )
    notices.extend(
        await _day_before_notices(
            session,
            organization_id=organization_id,
            queue_id=queue_id,
            today=today,
            policy=policy,
            facts=facts,
            base=base,
            starts=starts,
        )
    )
    return tuple(notices)


def _row_context(base: dict[str, object], row: object, start: TurnDayStart) -> dict[str, object]:
    values = cast(dict[str, object], row)
    session_id = values["queue_session_id"]
    return {
        **base,
        "service_date": cast(date, values["service_date"]).isoformat(),
        "now_serving_number": None,
        "queue_entry_id": str(values["id"]),
        "expected_revision": int(cast(int, values["revision"])),
        "ticket_number": int(cast(int, values["ticket_number"])),
        "ticket_code": ticket_code(
            cast(str | None, base.get("display_code")), int(cast(int, values["ticket_number"]))
        ),
        "present": False,
        "queue_session_id": str(session_id) if session_id else None,
        "session_display_name": values["session_display_name"],
        "planned_start_at": _iso(start.planned_start_at),
        "reported_start_at": _iso(start.reported_start_at) if start.delayed else None,
    }


async def _ahead(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    service_date: date,
    policy: QueueTurnPolicy,
    entry_id: UUID,
    orders: dict[date, object],
) -> TurnsAhead:
    if service_date not in orders:
        orders[service_date] = await load_turn_order(
            session,
            organization_id=organization_id,
            queue_id=queue_id,
            service_date=service_date,
            policy=policy,
        )
    counted = ahead_of(orders[service_date], entry_id)  # type: ignore[arg-type]
    return TurnsAhead(total=counted.total, on_site=counted.on_site, remote=counted.remote)


async def _delay_notices(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    today: date,
    policy: QueueTurnPolicy,
    facts: QueueDayFacts,
    base: dict[str, object],
    starts: TurnDayStarts,
) -> list[TurnNotice]:
    params = {"organization_id": organization_id, "queue_id": queue_id, "today": today}
    rows = (await session.execute(_DELAYED_CANDIDATES, params)).mappings().all()
    orders: dict[date, object] = {}
    notices: list[TurnNotice] = []
    for row in rows:
        service_date = cast(date, row["service_date"])
        start = await starts.get(service_date, cast(UUID | None, row["queue_session_id"]))
        delay = start.delay
        if delay is None or not start.delayed or row["admitted_at"] >= delay.created_at:
            continue
        entry_id = cast(UUID, row["id"])
        ahead = await _ahead(
            session, organization_id, queue_id, service_date, policy, entry_id, orders
        )
        context = {**_row_context(base, dict(row), start), "ahead_total": ahead.total}
        notices.append(
            TurnNotice(
                organization_id=organization_id,
                queue_entry_id=entry_id,
                recipient_party_id=cast(UUID, row["subject_party_id"]),
                purpose=DELAYED,
                max_per_purpose=1,
                max_auto_per_turn=_UNCAPPED,
                render_context=context,
                expires_at=max(
                    delay.starts_at + timedelta(hours=2), facts.now + timedelta(hours=1)
                ),
                dedupe_token=str(delay.delay_id),
            )
        )
    return notices


async def _day_before_notices(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    today: date,
    policy: QueueTurnPolicy,
    facts: QueueDayFacts,
    base: dict[str, object],
    starts: TurnDayStarts,
) -> list[TurnNotice]:
    notice_at = policy.day_before_notice_at
    zone = ZoneInfo(facts.timezone)
    if notice_at is None or facts.now.astimezone(zone).time() < notice_at:
        return []
    tomorrow = today + timedelta(days=1)
    rows = (
        (
            await session.execute(
                _TOMORROW,
                {
                    "organization_id": organization_id,
                    "queue_id": queue_id,
                    "tomorrow": tomorrow,
                    "today": today,
                    "tz": facts.timezone,
                },
            )
        )
        .mappings()
        .all()
    )
    orders: dict[date, object] = {}
    notices: list[TurnNotice] = []
    for row in rows:
        entry_id = cast(UUID, row["id"])
        start = await starts.get(tomorrow, cast(UUID | None, row["queue_session_id"]))
        ahead = await _ahead(session, organization_id, queue_id, tomorrow, policy, entry_id, orders)
        estimate = await estimate_for_entry(
            session,
            organization_id=organization_id,
            queue_id=queue_id,
            service_date=tomorrow,
            ahead=ahead,
            policy=policy,
            start=start,
            entry_id=entry_id,
        )
        context = {
            **_row_context(base, dict(row), start),
            "ahead_total": ahead.total,
            "earliest_at": _iso(estimate.earliest_at),
            "latest_at": _iso(estimate.latest_at),
            "likely_at": _iso(estimate.likely_at),
            "estimate_basis": estimate.basis,
            "release_operation": "queue_leave",
        }
        expires = start.start_at or datetime.combine(tomorrow, time(12, 0), zone)
        notices.append(
            TurnNotice(
                organization_id=organization_id,
                queue_entry_id=entry_id,
                recipient_party_id=cast(UUID, row["subject_party_id"]),
                purpose=DAY_BEFORE,
                max_per_purpose=1,
                max_auto_per_turn=_UNCAPPED,
                render_context=context,
                expires_at=expires,
            )
        )
    return notices


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None
