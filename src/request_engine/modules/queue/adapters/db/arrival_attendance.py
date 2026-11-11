"""Physical arrival in a queue marks the Reservation's attendance (B1).

The primitive is Booking's ``request_cmd.record_reservation_queue_arrival`` (migration
0026): queue commands call it in their own transaction after the service-queue lock, so
the automatic no-show can no longer mark absent a patient who is in the room.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def record_reservation_arrival(
    session: AsyncSession, organization_id: UUID, reservation_id: UUID | None
) -> bool:
    if reservation_id is None:
        return False
    return bool(
        (
            await session.execute(
                text(
                    "SELECT request_cmd.record_reservation_queue_arrival("
                    ":organization_id, :reservation_id)"
                ),
                {"organization_id": organization_id, "reservation_id": reservation_id},
            )
        ).scalar_one()
    )
