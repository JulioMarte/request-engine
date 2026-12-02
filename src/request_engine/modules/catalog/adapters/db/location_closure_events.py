"""PII-free Outbox fact for a Location closure that may cover booked appointments.

Catalog owns Location schedule truth only. It never inspects or mutates Reservations;
the fact lets the worker composition ask Booking which confirmed appointments the
closed range covers and lets Communications notify each patient (``reservation_changed``
with ``reason = day_closed``). The free-text closure reason is not included; the
optional ``patient_reason`` is a code of the closed vocabulary in
``catalog.contracts.patient_reasons`` (key omitted when the operator gave none).
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.catalog.contracts.patient_reasons import (
    PatientReasonCode,
    is_patient_reason,
)
from request_engine.platform.outbox.postgres import append_outbox


async def append_location_closed(
    session: AsyncSession,
    *,
    organization_id: UUID,
    location_id: UUID,
    exception_id: UUID,
    start_at: datetime,
    end_at: datetime,
    patient_reason: PatientReasonCode | None = None,
) -> None:
    payload: dict[str, object] = {
        "location_id": str(location_id),
        "exception_id": str(exception_id),
        "start_at": start_at.isoformat(),
        "end_at": end_at.isoformat(),
    }
    if patient_reason is not None:
        payload["patient_reason"] = patient_reason
    await append_outbox(
        session,
        organization_id=organization_id,
        event_type="catalog.location_closed.v1",
        aggregate_kind="LocationHoursException",
        aggregate_id=exception_id,
        payload=payload,
    )


def stored_patient_reason(value: object) -> PatientReasonCode | None:
    """A patient reason read back from an idempotency receipt (None when absent)."""

    if value is None:
        return None
    if not is_patient_reason(value):
        raise ValueError("stored patient_reason is invalid")
    return value
