"""«Esta cita es de otra persona»: staff move an appointment to the right patient.

Time, Resources, service, Location, commercial commitment and booked-by provenance stay;
only the subject Party changes. The old subject's attendance answer stops counting and
their customer arrival estimate is superseded. HUMAN staff only (the engine refuses an
AGENT even with the capability): the assistant never re-assigns whose appointment it is.
"""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.booking.contracts.appointments import Reservation

MAX_SUBJECT_CHANGE_REASON = 250


@dataclass(frozen=True, slots=True)
class ChangeReservationSubjectCommand:
    organization_id: UUID
    principal_id: UUID
    reservation_id: UUID
    subject_party_id: UUID
    expected_revision: int
    idempotency_key: str
    reason: str | None = None


class ChangeReservationSubjectHandler(Protocol):
    async def change_reservation_subject(
        self, command: ChangeReservationSubjectCommand
    ) -> Reservation: ...


async def change_reservation_subject(
    handler: ChangeReservationSubjectHandler, command: ChangeReservationSubjectCommand
) -> Reservation:
    if not command.idempotency_key:
        raise ValueError("idempotency_key is required")
    if command.expected_revision <= 0:
        raise ValueError("expected_revision must be positive")
    if command.reason is not None and (
        command.reason != command.reason.strip()
        or not 1 <= len(command.reason) <= MAX_SUBJECT_CHANGE_REASON
    ):
        raise ValueError("reason must be 1..250 trimmed characters")
    return await handler.change_reservation_subject(command)
