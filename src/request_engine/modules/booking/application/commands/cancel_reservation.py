from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.booking.contracts.appointments import Reservation
from request_engine.modules.catalog.contracts.patient_reasons import (
    PatientReasonCode,
    is_patient_reason,
)
from request_engine.platform.security.inbound_contact import InboundContact


@dataclass(frozen=True, slots=True)
class CancelReservationCommand:
    organization_id: UUID
    principal_id: UUID
    reservation_id: UUID
    idempotency_key: str
    expected_revision: int
    reason: str | None = None
    allow_subject_override: bool = False
    inbound_contact: InboundContact | None = None
    # Code the patient may be told (business cancellation only); ``reason`` stays
    # internal and never reaches the patient.
    patient_reason: PatientReasonCode | None = None


class CancelReservationHandler(Protocol):
    async def cancel_reservation(self, command: CancelReservationCommand) -> Reservation: ...


async def cancel_reservation(
    handler: CancelReservationHandler,
    command: CancelReservationCommand,
) -> Reservation:
    if not command.idempotency_key:
        raise ValueError("idempotency_key is required")
    if command.expected_revision <= 0:
        raise ValueError("expected_revision must be positive")
    if command.patient_reason is not None and not is_patient_reason(command.patient_reason):
        raise ValueError("patient_reason is not a known code")
    return await handler.cancel_reservation(command)
