"""End-of-day close of a service queue's past days (B4).

A QueueEntry belongs to one service day. Entries of a past day that are still
``waiting`` or ``called`` are closed so they stop counting and stop blocking:

* never arrived (remote turn, called or not) -> ``no_show``;
* called and present -> ``completed``: the office called them in and they were there
  (2026-11-25: offices that only say «llama al siguiente» never start a ServiceSession,
  and a week of attended patients had ended ``cancelled``). No execution timestamps are
  written: ``day_closed_at`` marks it as closed by the day, not by Delivery
  (migration 0059 admits exactly this transition);
* present but never called -> ``cancelled`` (somebody went home without a consultation;
  the ``queue.day_closed.v1`` fact carries the counts so the owner can be told);
* ``serving`` is left for staff to finish.

Called by every admission/calling command under the service-queue row lock (close on
touch) and by the worker's queue-day stream for queues nobody touches.
"""

from datetime import date
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.platform.outbox.postgres import append_outbox


async def close_past_service_days(
    session: AsyncSession, organization_id: UUID, queue_id: UUID, today: date
) -> int:
    rows = (
        await session.execute(
            text(
                """
                UPDATE request_engine.queue_entries
                   SET status = CASE
                           WHEN arrived_at IS NULL THEN 'no_show'
                           WHEN status = 'called' THEN 'completed'
                           ELSE 'cancelled'
                       END,
                       day_closed_at = clock_timestamp(),
                       revision = revision + 1,
                       updated_at = clock_timestamp()
                 WHERE organization_id = :organization_id
                   AND service_queue_id = :queue_id
                   AND service_date < :today
                   AND status IN ('waiting', 'called')
                RETURNING service_date, status
                """
            ),
            {"organization_id": organization_id, "queue_id": queue_id, "today": today},
        )
    ).all()
    by_day: dict[date, dict[str, int]] = {}
    for service_date, status in rows:
        counts = by_day.setdefault(service_date, {"no_show": 0, "cancelled": 0, "completed": 0})
        counts[str(status)] += 1
    for service_date, counts in sorted(by_day.items()):
        await append_outbox(
            session,
            organization_id=organization_id,
            event_type="queue.day_closed.v1",
            aggregate_kind="ServiceQueue",
            aggregate_id=queue_id,
            payload={
                "queue_id": str(queue_id),
                "service_date": service_date.isoformat(),
                "remote_never_arrived": counts["no_show"],
                "present_not_served": counts["cancelled"],
                "called_and_present": counts["completed"],
            },
        )
    return len(rows)
