"""PII-free Outbox fact for a Location closure that may cover booked appointments.

Catalog owns Location schedule truth only. It never inspects or mutates Reservations;
the fact lets the worker composition ask Booking which confirmed appointments the
closed range covers and lets Communications notify each patient (``reservation_changed``
with ``reason = day_closed``). The free-text closure reason is not included.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.platform.outbox.postgres import append_outbox


async def append_location_closed(
    session: AsyncSession,
    *,
    organization_id: UUID,
    location_id: UUID,
    exception_id: UUID,
    start_at: datetime,
    end_at: datetime,
) -> None:
    await append_outbox(
        session,
        organization_id=organization_id,
        event_type="catalog.location_closed.v1",
        aggregate_kind="LocationHoursException",
        aggregate_id=exception_id,
        payload={
            "location_id": str(location_id),
            "exception_id": str(exception_id),
            "start_at": start_at.isoformat(),
            "end_at": end_at.isoformat(),
        },
    )
