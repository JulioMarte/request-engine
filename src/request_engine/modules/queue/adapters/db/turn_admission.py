"""Admission rules of a remote turn (design ``fila`` §3.6; owner defaults 2026-11-11).

Remote turns are what keeps the «6 a. m. line» from moving into the phone, so they are
issued only when all of these hold (checked under the service-queue row lock):

* the queue issues remote turns (``remote_tickets``);
* the clinic is open today and its opening time has come (``remote_open_at``, else the
  earliest opening of the queue location's operational hours for today); not after the
  last closing time. A queue whose location has no hours today has no time gate;
* the day's cap is not reached, and remote turns stay within the cap minus the walk-in
  reserve (``on_site_reserved_percent``, 30 % by default). Without ``daily_cap`` the
  reserve has nothing to apply to (documented limitation until the estimator's day
  capacity is used for it);
* the sender's number has not taken ``max_tickets_per_contact_per_day`` turns today.
"""

from datetime import date, datetime, time
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.application.errors import QueueTurnNotAdmissible
from request_engine.modules.queue.domain.turn_policy import QueueTurnPolicy


async def require_remote_turn_admissible(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    service_date: date,
    policy: QueueTurnPolicy,
    contact_point_id: UUID | None,
) -> None:
    if not policy.remote_tickets:
        raise QueueTurnNotAdmissible(queue_id, "remote_turns_disabled")
    await _require_open_now(session, organization_id, queue_id, policy)
    counts = (
        await session.execute(
            text(
                """
                SELECT count(*) FILTER (WHERE status <> 'cancelled') AS issued,
                       count(*) FILTER (WHERE status <> 'cancelled'
                                          AND joined_presence = 'remote') AS remote
                  FROM request_engine.queue_entries
                 WHERE organization_id = :organization_id AND service_queue_id = :queue_id
                   AND service_date = :service_date
                """
            ),
            {
                "organization_id": organization_id,
                "queue_id": queue_id,
                "service_date": service_date,
            },
        )
    ).one()
    if policy.daily_cap is not None and int(counts[0]) >= policy.daily_cap:
        raise QueueTurnNotAdmissible(queue_id, "daily_cap_reached")
    remote_cap = policy.remote_cap()
    if remote_cap is not None and int(counts[1]) >= remote_cap:
        raise QueueTurnNotAdmissible(queue_id, "remote_cap_reached")
    if contact_point_id is not None:
        taken = (
            await session.execute(
                text(
                    """
                    SELECT count(*) FROM request_engine.queue_entries
                     WHERE organization_id = :organization_id
                       AND joined_contact_point_id = :contact_point_id
                       AND service_date = :service_date AND status <> 'cancelled'
                    """
                ),
                {
                    "organization_id": organization_id,
                    "contact_point_id": contact_point_id,
                    "service_date": service_date,
                },
            )
        ).scalar_one()
        if int(taken) >= policy.max_tickets_per_contact_per_day:
            raise QueueTurnNotAdmissible(queue_id, "contact_ticket_cap_reached")


async def _require_open_now(
    session: AsyncSession, organization_id: UUID, queue_id: UUID, policy: QueueTurnPolicy
) -> None:
    row = (
        await session.execute(
            text(
                """
                WITH clock AS (
                    SELECT (clock_timestamp() AT TIME ZONE
                            request_engine.service_queue_timezone(:organization_id, :queue_id))
                           AS local_now
                )
                SELECT clock.local_now,
                       min(h.local_start) AS opens, max(h.local_end) AS closes
                  FROM clock
                  LEFT JOIN request_engine.service_queues q
                    ON q.organization_id = :organization_id AND q.id = :queue_id
                  LEFT JOIN request_engine.location_operational_hours h
                    ON h.organization_id = q.organization_id AND h.location_id = q.location_id
                   AND h.active
                   AND h.weekday = extract(isodow FROM clock.local_now)::int - 1
                   AND (h.valid_from IS NULL OR h.valid_from <= clock.local_now::date)
                   AND (h.valid_until IS NULL OR h.valid_until >= clock.local_now::date)
                 GROUP BY clock.local_now
                """
            ),
            {"organization_id": organization_id, "queue_id": queue_id},
        )
    ).one()
    local_now = cast(datetime, row[0]).time()
    opens = cast(time | None, row[1])
    closes = cast(time | None, row[2])
    open_at = policy.remote_open_at or opens
    if open_at is not None and local_now < open_at:
        raise QueueTurnNotAdmissible(
            queue_id, "remote_turns_not_open_yet", opens_at=open_at.strftime("%H:%M")
        )
    if closes is not None and local_now >= closes:
        raise QueueTurnNotAdmissible(queue_id, "remote_turns_closed_for_today")
