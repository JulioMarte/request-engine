"""Staff correct who an appointment is for: a patient or a visitador médico.

Booked as a patient by mistake (or vice versa), the desk fixes the mark instead of
cancelling and booking again. Time, Resources, service, Location, subject Party,
commercial commitment and booked-by provenance stay; only ``visit_kind`` changes.
Before arrival only: once checked in (or in a queue) the queue already decided the
turn's priority at admission, so the desk moves the turn instead (``queue.set_priority``).
HUMAN staff, or the business agent under a staff member's delegation.
"""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.booking.contracts.appointments import VISIT_KINDS, Reservation

MAX_VISIT_KIND_CHANGE_REASON = 250


@dataclass(frozen=True, slots=True)
class ChangeReservationVisitKindCommand:
    organization_id: UUID
    principal_id: UUID
    reservation_id: UUID
    visit_kind: str
    expected_revision: int
    idempotency_key: str
    reason: str | None = None


class ChangeReservationVisitKindHandler(Protocol):
    async def change_reservation_visit_kind(
        self, command: ChangeReservationVisitKindCommand
    ) -> Reservation: ...


async def change_reservation_visit_kind(
    handler: ChangeReservationVisitKindHandler, command: ChangeReservationVisitKindCommand
) -> Reservation:
    if not command.idempotency_key:
        raise ValueError("idempotency_key is required")
    if command.expected_revision <= 0:
        raise ValueError("expected_revision must be positive")
    if command.visit_kind not in VISIT_KINDS:
        raise ValueError("visit_kind must be patient or medical_visitor")
    if command.reason is not None and (
        command.reason != command.reason.strip()
        or not 1 <= len(command.reason) <= MAX_VISIT_KIND_CHANGE_REASON
    ):
        raise ValueError("reason must be 1..250 trimmed characters")
    return await handler.change_reservation_visit_kind(command)
