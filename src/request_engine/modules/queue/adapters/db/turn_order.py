"""The one definition of a service day's calling order and of «how many are ahead».

Before this module, ``queue.status`` excluded held and skipped entries from «ahead»
while the live-capacity customer read counted every waiting entry (B2), and calling was
pure FIFO by admission even for a patient whose appointment hour had come (B11).

Order of the waiting entries of one queue and service day:

1. with ``ordering = appointment_first``: present patients whose Reservation start has
   come, by Reservation start;
2. everybody else by admission (``admitted_at``, ``id``) - which is ticket-number order.
   With ``missed_turn = lose_place`` a remote turn that was passed while away is ordered
   by its arrival instead.

«Ahead» of an entry counts the waiting entries before it in that order that are not
parked by an active recall hold. A skipped entry still counts: a skip only defers it by
one call. ``call_next`` selects the first entry in the same order that is present, not
held and not skipped, and stamps ``passed_while_remote_at`` on the remote turns it
passed over (they keep their place: on arrival they are first again).
"""

from dataclasses import dataclass
from datetime import date
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.domain.turn_policy import (
    MissedTurn,
    QueueTurnPolicy,
    TurnOrdering,
)

_ORDERED = """
WITH waiting AS (
    SELECT e.id, e.ticket_number, e.arrived_at, e.admitted_at, e.passed_while_remote_at,
           EXISTS (
               SELECT 1 FROM request_engine.queue_entry_recall_holds h
                WHERE h.organization_id = e.organization_id
                  AND h.queue_entry_id = e.id AND h.released_at IS NULL
                  AND (h.condition_kind <> 'until_time' OR h.until_at > clock_timestamp())
           ) AS held,
           EXISTS (
               SELECT 1 FROM request_engine.queue_entry_skips s
                WHERE s.organization_id = e.organization_id
                  AND s.queue_entry_id = e.id AND s.consumed_at IS NULL
           ) AS skipped,
           CASE WHEN :appointment_first AND e.arrived_at IS NOT NULL
                     AND lower(r.during) <= clock_timestamp()
                THEN lower(r.during) END AS priority_at,
           CASE WHEN :lose_place AND e.passed_while_remote_at IS NOT NULL
                THEN COALESCE(e.arrived_at, clock_timestamp())
                ELSE e.admitted_at END AS order_at
      FROM request_engine.queue_entries e
      LEFT JOIN request_engine.reservations r
        ON r.organization_id = e.organization_id AND r.id = e.reservation_id
     WHERE e.organization_id = :organization_id
       AND e.service_queue_id = :queue_id
       AND e.service_date = :service_date
       AND e.status = 'waiting'
), ordered AS (
    SELECT waiting.*,
           row_number() OVER (
               ORDER BY (priority_at IS NULL), priority_at, order_at, admitted_at, id
           ) AS position
      FROM waiting
)
"""


@dataclass(frozen=True, slots=True)
class EntriesAhead:
    total: int
    on_site: int
    remote: int


def _order_params(
    organization_id: UUID, queue_id: UUID, service_date: date, policy: QueueTurnPolicy
) -> dict[str, object]:
    return {
        "organization_id": organization_id,
        "queue_id": queue_id,
        "service_date": service_date,
        "appointment_first": policy.ordering is TurnOrdering.APPOINTMENT_FIRST,
        "lose_place": policy.missed_turn is MissedTurn.LOSE_PLACE,
    }


async def queue_service_day(session: AsyncSession, organization_id: UUID, queue_id: UUID) -> date:
    """Today in the queue's timezone (location, else organization default, else UTC)."""

    return cast(
        date,
        (
            await session.execute(
                text(
                    "SELECT (clock_timestamp() AT TIME ZONE "
                    "request_engine.service_queue_timezone(:organization_id, :queue_id))::date"
                ),
                {"organization_id": organization_id, "queue_id": queue_id},
            )
        ).scalar_one(),
    )


async def entries_ahead(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    service_date: date,
    entry_id: UUID,
    policy: QueueTurnPolicy,
) -> EntriesAhead:
    row = (
        await session.execute(
            text(
                _ORDERED
                + """
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE o.arrived_at IS NOT NULL) AS on_site,
                       count(*) FILTER (WHERE o.arrived_at IS NULL) AS remote
                  FROM ordered o, ordered me
                 WHERE me.id = :entry_id
                   AND o.position < me.position
                   AND NOT o.held
                """
            ),
            {
                **_order_params(organization_id, queue_id, service_date, policy),
                "entry_id": entry_id,
            },
        )
    ).one()
    return EntriesAhead(total=int(row[0]), on_site=int(row[1]), remote=int(row[2]))


async def select_next_present_entry(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    service_date: date,
    policy: QueueTurnPolicy,
    stamp_passed: bool,
) -> UUID | None:
    """First present, unheld, unskipped waiting entry; stamp remote turns passed over.

    Runs under the service-queue row lock, so the waiting set cannot change between the
    ordered read and the entry lock taken here.
    """

    params = _order_params(organization_id, queue_id, service_date, policy)
    selected = (
        await session.execute(
            text(
                _ORDERED
                + """
                SELECT id, position FROM ordered
                 WHERE arrived_at IS NOT NULL AND NOT held AND NOT skipped
                 ORDER BY position LIMIT 1
                """
            ),
            params,
        )
    ).first()
    if selected is None:
        return None
    entry_id = cast(UUID, selected[0])
    if stamp_passed:
        await _stamp_passed_remote(session, params, int(selected[1]))
    await session.execute(
        text(
            "SELECT 1 FROM request_engine.queue_entries "
            "WHERE organization_id = :organization_id AND id = :entry_id FOR UPDATE"
        ),
        {"organization_id": organization_id, "entry_id": entry_id},
    )
    return entry_id


async def _stamp_passed_remote(
    session: AsyncSession, params: dict[str, object], position: int
) -> None:
    await session.execute(
        text(
            _ORDERED
            + """
            UPDATE request_engine.queue_entries e
               SET passed_while_remote_at = clock_timestamp(), revision = e.revision + 1
              FROM ordered o
             WHERE e.organization_id = :organization_id
               AND e.id = o.id
               AND o.position < :position
               AND o.arrived_at IS NULL
               AND NOT o.held
               AND o.passed_while_remote_at IS NULL
            """
        ),
        {**params, "position": position},
    )


async def now_serving_number(
    session: AsyncSession, *, organization_id: UUID, queue_id: UUID, service_date: date
) -> int | None:
    """Ticket number of the most recently called entry of the day («van por el 6»)."""

    value = (
        await session.execute(
            text(
                """
                SELECT ticket_number FROM request_engine.queue_entries
                 WHERE organization_id = :organization_id AND service_queue_id = :queue_id
                   AND service_date = :service_date AND called_at IS NOT NULL
                 ORDER BY called_at DESC, id DESC LIMIT 1
                """
            ),
            {
                "organization_id": organization_id,
                "queue_id": queue_id,
                "service_date": service_date,
            },
        )
    ).scalar_one_or_none()
    return None if value is None else int(value)
