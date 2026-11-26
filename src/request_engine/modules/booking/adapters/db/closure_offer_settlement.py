"""A Reservation that still has an open closure offer is moved by the ordinary reschedule.

The times a closure offer holds are held *for that appointment*. Simulated week
(2026-11-25): the patient asked for «el viernes a las 8», a time held for her, through
the ordinary reschedule and was refused (her own hold counted as somebody else's claim);
she then took another time and her three holds kept blocking everybody until they
expired.

Inside the reschedule transaction (Reservation already ``FOR UPDATE``, authority checked):

1. ``lock_open_offer`` locks the open item; ``release_own_offer`` locks its held slots,
   then the Resources of their holds together with the reschedule's own Resources in
   one sorted pass (lock order: Reservation -> item -> slots -> Resources -> holds, the
   accept command's order with the Resources taken once), and gives the held times back;
2. the ordinary revalidation then sees those times free (a stale option rolls the whole
   transaction back and the holds stay);
3. ``close_moved_offer`` marks the item ``moved`` and the slot whose start was taken (if
   any) ``taken``.

``appointments_closure_offer_accept`` stays the direct way to take a held time by its
number; this makes the ordinary path agree with it instead of contradicting it.
"""

import contextlib
from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.adapters.db.reservation_commands import lock_resource_ids
from request_engine.modules.booking.adapters.db.slot_offer_capacity import (
    PostgresSlotOfferCapacity,
)
from request_engine.modules.booking.application.errors import CapacityHoldNotActive
from request_engine.modules.booking.contracts.slot_offer_capacity import ReleaseSlotOfferHold

OPEN_ITEM_STATUSES = ("offered", "call_list")


@dataclass(frozen=True, slots=True)
class ReleasedOffer:
    item_id: UUID
    # Slot row id by the start it held (only the slots this transaction released).
    slot_by_start: dict[datetime, UUID]


async def lock_open_offer(
    session: AsyncSession, organization_id: UUID, reservation_id: UUID
) -> UUID | None:
    """The Reservation's open closure offer item, locked; None when it has none (the
    ordinary reschedule is then unchanged)."""

    return cast(
        UUID | None,
        (
            await session.execute(
                text(
                    "SELECT id FROM request_engine.closure_offer_items "
                    "WHERE organization_id = :org AND reservation_id = :rid "
                    "AND status = ANY(CAST(:open AS text[])) "
                    "ORDER BY created_at DESC LIMIT 1 FOR UPDATE"
                ),
                {"org": organization_id, "rid": reservation_id, "open": list(OPEN_ITEM_STATUSES)},
            )
        ).scalar_one_or_none(),
    )


async def release_own_offer(
    session: AsyncSession,
    organization_id: UUID,
    item_id: UUID,
    *,
    reschedule_resource_ids: tuple[UUID, ...],
) -> ReleasedOffer:
    """Give back the times the locked open item holds for its Reservation."""

    slots = (
        await session.execute(
            text(
                "SELECT id, hold_id, start_at FROM request_engine.closure_offer_slots "
                "WHERE organization_id = :org AND item_id = :item AND status = 'held' "
                "ORDER BY ordinal FOR UPDATE"
            ),
            {"org": organization_id, "item": item_id},
        )
    ).all()
    hold_ids = [str(row[1]) for row in slots]
    held_resources = (
        await session.execute(
            text(
                "SELECT DISTINCT resource_id FROM request_engine.capacity_claims "
                "WHERE organization_id = :org AND hold_id = ANY(CAST(:holds AS uuid[])) "
                "AND status = 'active'"
            ),
            {"org": organization_id, "holds": hold_ids},
        )
    ).scalars()
    # One sorted pass over the holds' Resources and the reschedule's own (old claims and
    # the requested ones that exist: an unknown id is refused by the revalidation later).
    wanted = {*reschedule_resource_ids, *(cast(UUID, value) for value in held_resources)}
    existing = (
        await session.execute(
            text(
                "SELECT id FROM request_engine.resources WHERE organization_id = :org "
                "AND id = ANY(CAST(:ids AS uuid[]))"
            ),
            {"org": organization_id, "ids": [str(value) for value in wanted]},
        )
    ).scalars()
    await lock_resource_ids(
        session, organization_id, tuple(cast(UUID, value) for value in existing)
    )
    capacity = PostgresSlotOfferCapacity()
    for slot_id, hold_id, _ in slots:
        # Already terminal (its deadline released it meanwhile): only the slot row moves.
        with contextlib.suppress(CapacityHoldNotActive):
            await capacity.release_slot_offer_hold(
                session,
                ReleaseSlotOfferHold(
                    organization_id=organization_id,
                    hold_id=cast(UUID, hold_id),
                    terminal_status="released",
                ),
            )
        await session.execute(
            text(
                "UPDATE request_engine.closure_offer_slots SET status = 'released', "
                "updated_at = clock_timestamp() WHERE organization_id = :org AND id = :id"
            ),
            {"org": organization_id, "id": slot_id},
        )
    return ReleasedOffer(
        item_id=item_id,
        slot_by_start={cast(datetime, row[2]): cast(UUID, row[0]) for row in slots},
    )


async def close_moved_offer(
    session: AsyncSession, organization_id: UUID, offer: ReleasedOffer, *, moved_to: datetime
) -> None:
    """The Reservation moved: the offer is answered (``moved``), whichever path moved it."""

    taken = offer.slot_by_start.get(moved_to)
    if taken is not None:
        await session.execute(
            text(
                "UPDATE request_engine.closure_offer_slots SET status = 'taken', "
                "updated_at = clock_timestamp() WHERE organization_id = :org AND id = :id"
            ),
            {"org": organization_id, "id": taken},
        )
    await session.execute(
        text(
            "UPDATE request_engine.closure_offer_items SET status = 'moved', "
            "answered_at = COALESCE(answered_at, clock_timestamp()), "
            "moved_to_start_at = :moved_to, revision = revision + 1, "
            "updated_at = clock_timestamp() WHERE organization_id = :org AND id = :item"
        ),
        {"org": organization_id, "item": offer.item_id, "moved_to": moved_to},
    )
