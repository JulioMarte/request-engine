"""F1 (ADR 0030): a service attended only by arrival order offers and books no times.

The mode lives in Catalog's effective booking policy (``attendance_mode``; absent =
``appointment``). Booking refuses every timed path for ``arrival`` and names the active
service queues linked to the offering, so the caller knows where to take a turn. Read
only: the queue rows are identities and labels, never authority.
"""

from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.application.errors import OfferingIsArrivalOnly

ARRIVAL_ONLY = "arrival"


def attendance_mode(booking_policy: object) -> str:
    if isinstance(booking_policy, dict):
        mode = cast(dict[str, object], booking_policy).get("attendance_mode")
        if isinstance(mode, str):
            return mode
    return "appointment"


async def require_timed_attendance(
    session: AsyncSession,
    *,
    organization_id: UUID,
    offering_version_id: UUID,
    booking_policy: object,
) -> None:
    """Raise ``OfferingIsArrivalOnly`` when the effective policy is arrival-only."""

    if attendance_mode(booking_policy) != ARRIVAL_ONLY:
        return
    offering_id = cast(
        UUID,
        (
            await session.execute(
                text(
                    "SELECT offering_id FROM request_engine.offering_versions "
                    "WHERE organization_id = :organization_id AND id = :offering_version_id"
                ),
                {"organization_id": organization_id, "offering_version_id": offering_version_id},
            )
        ).scalar_one(),
    )
    rows = (
        await session.execute(
            text(
                """
                SELECT id, display_name FROM request_engine.service_queues
                 WHERE organization_id = :organization_id AND offering_id = :offering_id
                   AND active
                 ORDER BY display_name, id
                """
            ),
            {"organization_id": organization_id, "offering_id": offering_id},
        )
    ).all()
    raise OfferingIsArrivalOnly(
        offering_id,
        offering_version_id,
        tuple((cast(UUID, row[0]), cast(str, row[1])) for row in rows),
    )
