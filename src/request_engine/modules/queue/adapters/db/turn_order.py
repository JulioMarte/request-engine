"""The one definition of a service day's calling order and of «how many are ahead».

Before this module, ``queue.status`` excluded held and skipped entries from «ahead»
while the live-capacity customer read counted every waiting entry (B2), and calling was
pure FIFO by admission even for a patient whose appointment hour had come (B11).

Base order of the waiting entries of one queue and service day (F7e/Q1):

1. with ``ordering = appointment_first``: present patients whose Reservation start has
   come, by Reservation start;
2. everybody else by session (ADR 0030: the morning session before the afternoon one,
   by the session's start; a turn without session first), then by admission
   (``admitted_at``, ``id``) - which is ticket-number order within the session.
   With ``missed_turn = lose_place`` a remote turn that was passed while away is ordered
   by its arrival instead.

F7g (``docs/v3/44-queue-order-facts.md``) derives the calling order from that base and
the desk's append-only facts - priority kinds (urgent, preferential, visitor spacing)
and manual placements - in ``queue.domain.turn_ordering``. Without a fact the derived
order is the base order.

«Ahead» of an entry counts the waiting entries before it in that order that are not
parked by an active recall hold. A skipped entry still counts: a skip only defers it by
one call. ``call_next`` selects the first entry in the same order that is present, not
held and not skipped, and stamps ``passed_while_remote_at`` on the remote turns it
passed over (they keep their place: on arrival they are first again).
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.domain.turn_ordering import (
    TurnPlacement,
    TurnPriority,
    WaitingTurn,
    derive_turn_order,
)
from request_engine.modules.queue.domain.turn_policy import (
    MissedTurn,
    QueueTurnPolicy,
    TurnOrdering,
    VisitorSlot,
)

_LATEST_PRIORITY = """
    SELECT p.priority, p.reason, p.created_at
      FROM request_engine.queue_entry_priorities p
     WHERE p.organization_id = e.organization_id AND p.queue_entry_id = e.id
     ORDER BY p.created_at DESC, p.id DESC
     LIMIT 1
"""

_BASE = f"""
WITH waiting AS (
    SELECT e.id, e.arrived_at, e.admitted_at, e.passed_while_remote_at, e.queue_session_id,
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
                ELSE e.admitted_at END AS order_at,
           pr.priority, pr.created_at AS priority_set_at, qs.starts_at AS session_starts_at
      FROM request_engine.queue_entries e
      LEFT JOIN request_engine.queue_sessions qs
        ON qs.organization_id = e.organization_id AND qs.id = e.queue_session_id
      LEFT JOIN request_engine.reservations r
        ON r.organization_id = e.organization_id AND r.id = e.reservation_id
      LEFT JOIN LATERAL ({_LATEST_PRIORITY}) pr ON TRUE
     WHERE e.organization_id = :organization_id
       AND e.service_queue_id = :queue_id
       AND e.service_date = :service_date
       AND e.status = 'waiting'
)
SELECT id, arrived_at, passed_while_remote_at, queue_session_id, held, skipped,
       priority_at IS NOT NULL AS appointment_due, priority, priority_set_at
  FROM waiting
 ORDER BY (priority_at IS NULL), priority_at, session_starts_at NULLS FIRST, order_at,
          admitted_at, id
"""

_PLACEMENTS = """
SELECT DISTINCT ON (p.queue_entry_id) p.queue_entry_id, p.before_queue_entry_id, p.created_at
  FROM request_engine.queue_entry_placements p
  JOIN request_engine.queue_entries e
    ON e.organization_id = p.organization_id AND e.id = p.queue_entry_id
 WHERE p.organization_id = :organization_id
   AND e.service_queue_id = :queue_id
   AND e.service_date = :service_date
   AND e.status = 'waiting'
 ORDER BY p.queue_entry_id, p.created_at DESC, p.id DESC
"""

_PATIENTS_SINCE_LAST_VISITOR = f"""
WITH calls AS (
    SELECT e.called_at,
           COALESCE((SELECT latest.priority FROM ({_LATEST_PRIORITY}) latest), 'none')
               = 'visitor' AS visitor
      FROM request_engine.queue_entries e
     WHERE e.organization_id = :organization_id
       AND e.service_queue_id = :queue_id
       AND e.service_date = :service_date
       AND e.called_at IS NOT NULL
)
SELECT count(*) FROM calls
 WHERE NOT visitor
   AND called_at > COALESCE(
       (SELECT max(called_at) FROM calls WHERE visitor), '-infinity'::timestamptz)
"""


@dataclass(frozen=True, slots=True)
class EntriesAhead:
    total: int
    on_site: int
    remote: int


@dataclass(frozen=True, slots=True)
class OrderedTurn:
    entry_id: UUID
    position: int
    present: bool
    held: bool
    skipped: bool
    passed_while_remote: bool
    queue_session_id: UUID | None = None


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
    """Today in the queue's timezone (location, else org default, else platform default)."""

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


async def load_turn_order(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    service_date: date,
    policy: QueueTurnPolicy,
) -> tuple[OrderedTurn, ...]:
    """Today's waiting entries in calling order (positions are 1-based)."""

    params = _order_params(organization_id, queue_id, service_date, policy)
    rows = (await session.execute(text(_BASE), params)).mappings().all()
    base = tuple(
        WaitingTurn(
            entry_id=cast(UUID, row["id"]),
            present=row["arrived_at"] is not None,
            held=bool(row["held"]),
            appointment_due=bool(row["appointment_due"]),
            priority=TurnPriority(cast(str | None, row["priority"]) or "none"),
            priority_set_at=cast(datetime | None, row["priority_set_at"]),
        )
        for row in rows
    )
    placements = tuple(
        TurnPlacement(
            entry_id=cast(UUID, row[0]),
            before_entry_id=cast(UUID | None, row[1]),
            created_at=cast(datetime, row[2]),
        )
        for row in (await session.execute(text(_PLACEMENTS), params)).all()
    )
    since_last = 0
    if policy.visitor_slot is VisitorSlot.BETWEEN and any(
        turn.priority is TurnPriority.VISITOR for turn in base
    ):
        since_last = int(
            (await session.execute(text(_PATIENTS_SINCE_LAST_VISITOR), params)).scalar_one()
        )
    order = derive_turn_order(
        base,
        placements,
        visitor_every_n_patients=policy.visitor_every_n_patients,
        patients_since_last_visitor=since_last,
        visitor_slot=policy.visitor_slot,
    )
    by_id = {cast(UUID, row["id"]): row for row in rows}
    return tuple(
        OrderedTurn(
            entry_id=entry_id,
            position=position,
            present=by_id[entry_id]["arrived_at"] is not None,
            held=bool(by_id[entry_id]["held"]),
            skipped=bool(by_id[entry_id]["skipped"]),
            passed_while_remote=by_id[entry_id]["passed_while_remote_at"] is not None,
            queue_session_id=cast(UUID | None, by_id[entry_id]["queue_session_id"]),
        )
        for position, entry_id in enumerate(order, start=1)
    )


def session_ahead_of(order: tuple[OrderedTurn, ...], entry_id: UUID) -> EntriesAhead:
    """Like ``ahead_of`` but only the entries of the same session (tanda) as ``entry_id``."""

    mine = next((turn for turn in order if turn.entry_id == entry_id), None)
    if mine is None:
        return EntriesAhead(total=0, on_site=0, remote=0)
    same = tuple(turn for turn in order if turn.queue_session_id == mine.queue_session_id)
    return ahead_of(same, entry_id)


def ahead_of(order: tuple[OrderedTurn, ...], entry_id: UUID) -> EntriesAhead:
    """Unheld waiting entries before ``entry_id`` (all zero when it is not waiting)."""

    before: list[OrderedTurn] = []
    for turn in order:
        if turn.entry_id == entry_id:
            counted = [item for item in before if not item.held]
            on_site = sum(1 for item in counted if item.present)
            return EntriesAhead(total=len(counted), on_site=on_site, remote=len(counted) - on_site)
        before.append(turn)
    return EntriesAhead(total=0, on_site=0, remote=0)


async def entries_ahead(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    service_date: date,
    entry_id: UUID,
    policy: QueueTurnPolicy,
) -> EntriesAhead:
    order = await load_turn_order(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        service_date=service_date,
        policy=policy,
    )
    return ahead_of(order, entry_id)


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

    Runs under the service-queue row lock, so the waiting set and the order facts cannot
    change between the ordered read and the entry lock taken here (every order fact is
    written under the same lock).
    """

    order = await load_turn_order(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        service_date=service_date,
        policy=policy,
    )
    selected = next(
        (turn for turn in order if turn.present and not turn.held and not turn.skipped), None
    )
    if selected is None:
        return None
    if stamp_passed:
        passed = [
            turn.entry_id
            for turn in order[: selected.position - 1]
            if not turn.present and not turn.held and not turn.passed_while_remote
        ]
        if passed:
            await session.execute(
                text(
                    """
                    UPDATE request_engine.queue_entries
                       SET passed_while_remote_at = clock_timestamp(), revision = revision + 1
                     WHERE organization_id = :organization_id AND id = ANY(:ids)
                       AND status = 'waiting' AND arrived_at IS NULL
                       AND passed_while_remote_at IS NULL
                    """
                ),
                {"organization_id": organization_id, "ids": passed},
            )
    await session.execute(
        text(
            "SELECT 1 FROM request_engine.queue_entries "
            "WHERE organization_id = :organization_id AND id = :entry_id FOR UPDATE"
        ),
        {"organization_id": organization_id, "entry_id": selected.entry_id},
    )
    return selected.entry_id


async def now_serving_number(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    service_date: date,
    queue_session_id: UUID | None = None,
) -> int | None:
    """Ticket number of the most recently called entry of the day («van por el 6»).

    With a session (ADR 0030) only that session's calls count: numbers restart per
    session, so «van por el 6» of the morning means nothing to the afternoon."""

    value = (
        await session.execute(
            text(
                """
                SELECT ticket_number FROM request_engine.queue_entries
                 WHERE organization_id = :organization_id AND service_queue_id = :queue_id
                   AND service_date = :service_date AND called_at IS NOT NULL
                   AND (CAST(:session_id AS uuid) IS NULL OR queue_session_id = :session_id)
                 ORDER BY called_at DESC, id DESC LIMIT 1
                """
            ),
            {
                "organization_id": organization_id,
                "queue_id": queue_id,
                "service_date": service_date,
                "session_id": queue_session_id,
            },
        )
    ).scalar_one_or_none()
    return None if value is None else int(value)
