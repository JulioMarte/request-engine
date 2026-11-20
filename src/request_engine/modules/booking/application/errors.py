from uuid import UUID

from request_engine.modules.booking.domain.errors import (
    AppointmentNoteInvalid as AppointmentNoteInvalid,
)
from request_engine.modules.booking.domain.errors import (
    BookingConfigurationError as BookingConfigurationError,
)
from request_engine.modules.booking.domain.errors import BookingError


class OfferingVersionNotBookable(BookingError):
    def __init__(self, offering_version_id: UUID) -> None:
        super().__init__(f"OfferingVersion {offering_version_id} is not bookable")
        self.offering_version_id = offering_version_id


class OfferingIsArrivalOnly(BookingError):
    """F1 (ADR 0030): the service is attended by arrival order; no time is offered or booked.

    ``queues`` are the active service queues linked to the offering, as
    ``(queue_id, display_name)``: where a turn is taken instead (``queue_join``).
    """

    def __init__(
        self,
        offering_id: UUID,
        offering_version_id: UUID,
        queues: tuple[tuple[UUID, str], ...],
    ) -> None:
        super().__init__(
            f"Offering {offering_id} is attended by arrival order; take a turn in its queue"
        )
        self.offering_id = offering_id
        self.offering_version_id = offering_version_id
        self.queues = queues


class OfferingVersionNotFound(BookingError):
    def __init__(self, offering_version_id: UUID) -> None:
        super().__init__(f"OfferingVersion {offering_version_id} was not found")
        self.offering_version_id = offering_version_id


class AppointmentOptionInvalid(BookingError):
    def __init__(self, reason: str) -> None:
        super().__init__(f"AppointmentOption is invalid: {reason}")
        self.reason = reason


class AppointmentOptionExpired(BookingError):
    def __init__(self) -> None:
        super().__init__("AppointmentOption has expired")


class AppointmentOptionStale(BookingError):
    def __init__(self, reason: str = "material booking configuration changed") -> None:
        super().__init__("AppointmentOption is stale")
        self.reason = reason


class InvalidResourceSelection(BookingError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AppointmentUnavailable(BookingError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SubjectAuthorityRequired(BookingError):
    def __init__(self, subject_party_id: UUID, scope_key: str) -> None:
        super().__init__(
            f"Principal is not authorized to act for Party {subject_party_id} in scope {scope_key}"
        )
        self.subject_party_id = subject_party_id
        self.scope_key = scope_key


class InvalidHoldExpiration(BookingError):
    def __init__(self) -> None:
        super().__init__("CapacityHold expires_at must be after the database wall-clock time")


class CapacityHoldNotFound(BookingError):
    def __init__(self, hold_id: UUID) -> None:
        super().__init__(f"CapacityHold {hold_id} was not found")
        self.hold_id = hold_id


class CapacityHoldNotActive(BookingError):
    def __init__(self, hold_id: UUID, status: str) -> None:
        super().__init__(f"CapacityHold {hold_id} is not active: {status}")
        self.hold_id = hold_id
        self.status = status


class CapacityHoldExpired(BookingError):
    def __init__(self, hold_id: UUID) -> None:
        super().__init__(f"CapacityHold {hold_id} has expired")
        self.hold_id = hold_id


class CapacityHoldRevisionConflict(BookingError):
    def __init__(self, hold_id: UUID, expected: int, actual: int) -> None:
        super().__init__(
            f"CapacityHold {hold_id} revision conflict: expected {expected}, current {actual}"
        )
        self.hold_id = hold_id
        self.expected = expected
        self.actual = actual


class ReservationNotFound(BookingError):
    def __init__(self, reservation_id: UUID) -> None:
        super().__init__(f"Reservation {reservation_id} was not found")
        self.reservation_id = reservation_id


class ReservationRevisionConflict(BookingError):
    def __init__(self, reservation_id: UUID, expected: int, actual: int) -> None:
        super().__init__(
            f"Reservation {reservation_id} revision conflict: expected {expected}, current {actual}"
        )
        self.reservation_id = reservation_id
        self.expected = expected
        self.actual = actual


class ReservationNotConfirmed(BookingError):
    def __init__(self, reservation_id: UUID, status: str) -> None:
        super().__init__(
            f"Reservation {reservation_id} is not confirmed for this operation: {status}"
        )
        self.reservation_id = reservation_id
        self.status = status


class ArrivalEstimateInvalid(BookingError):
    def __init__(self, reservation_id: UUID, reason: str) -> None:
        super().__init__(f"Reservation {reservation_id} arrival estimate is invalid: {reason}")
        self.reservation_id = reservation_id
        self.reason = reason


class ReservationNotCancellable(BookingError):
    def __init__(self, reservation_id: UUID, status: str) -> None:
        super().__init__(f"Reservation {reservation_id} cannot be cancelled from status {status}")
        self.reservation_id = reservation_id
        self.status = status


class ReservationNotReschedulable(BookingError):
    def __init__(self, reservation_id: UUID, status: str) -> None:
        super().__init__(f"Reservation {reservation_id} cannot be rescheduled from status {status}")
        self.reservation_id = reservation_id
        self.status = status


class ReservationAlreadyServed(BookingError):
    """The reservation's visit already completed, so its commitment is consumed."""

    def __init__(self, reservation_id: UUID) -> None:
        super().__init__(f"Reservation {reservation_id} visit was already served")
        self.reservation_id = reservation_id


ReservationStateConflict = (
    ReservationNotConfirmed | ReservationNotCancellable | ReservationNotReschedulable
)


class AppointmentNoteSupersedesUnknown(BookingError):
    def __init__(self, reservation_id: UUID, supersedes_note_id: UUID) -> None:
        super().__init__(f"note {supersedes_note_id} is not a note of Reservation {reservation_id}")
        self.reservation_id = reservation_id
        self.supersedes_note_id = supersedes_note_id


class AppointmentNoteAuthorUnavailable(BookingError):
    def __init__(self) -> None:
        super().__init__("the acting Principal cannot author notes in this organization")


class PatientReasonNotApplicable(BookingError):
    """A patient-facing reason was given for a change the patient side made itself.

    Only a business (operator override) cancellation or reschedule notifies the
    patient, so only it may carry ``patient_reason``.
    """

    def __init__(self, reservation_id: UUID) -> None:
        super().__init__("patient_reason applies only to a business cancellation or reschedule")
        self.reservation_id = reservation_id


class VisitKindNotAllowed(BookingError):
    """Only staff marks an appointment as a visitador médico's; a patient channel cannot."""

    def __init__(self, visit_kind: str) -> None:
        super().__init__("only staff can book an appointment for a visitador médico")
        self.visit_kind = visit_kind


class SubjectPartyNotFound(BookingError):
    """The Party an appointment should move to does not exist here or is inactive."""

    def __init__(self, party_id: UUID) -> None:
        super().__init__(f"Party {party_id} was not found or is inactive")
        self.party_id = party_id


class ReservationNotChangeable(BookingError):
    """The appointment cannot change subject (or visit kind) in its current state.

    ``reason``: ``not_confirmed``, ``already_served``, ``checked_in``, ``in_queue``,
    ``started``, ``same_subject`` or ``same_kind``.
    """

    def __init__(self, reservation_id: UUID, reason: str, *, change: str = "subject") -> None:
        super().__init__(f"Reservation {reservation_id} cannot change {change}: {reason}")
        self.reservation_id = reservation_id
        self.reason = reason


class HumanStaffRequired(BookingError):
    """The operation is reserved to a HUMAN staff Principal (never an agent)."""

    def __init__(self, principal_id: UUID) -> None:
        super().__init__("this operation is reserved to human staff")
        self.principal_id = principal_id


class ClosureNotFound(BookingError):
    """No active unavailable closure with that id (Location hours / Resource schedule)."""

    def __init__(self, closure_id: UUID) -> None:
        super().__init__(f"closure {closure_id} was not found")
        self.closure_id = closure_id


class ClosureOfferRunNotFound(BookingError):
    def __init__(self, run_id: UUID) -> None:
        super().__init__(f"closure offer run {run_id} was not found")
        self.run_id = run_id


class ClosureOfferNotFound(BookingError):
    """The appointment has no open closure offer (none, answered, resolved or skipped)."""

    def __init__(self, reference_id: UUID) -> None:
        super().__init__(f"no open closure offer for {reference_id}")
        self.reference_id = reference_id


class ClosureOfferSlotUnavailable(BookingError):
    """The held time is no longer held (expired, released, taken or stale)."""

    def __init__(self, reservation_id: UUID, ordinal: int) -> None:
        super().__init__(f"held alternative {ordinal} of {reservation_id} is not available")
        self.reservation_id = reservation_id
        self.ordinal = ordinal


class ClosureOfferRevisionConflict(BookingError):
    def __init__(self, item_id: UUID, expected: int, actual: int) -> None:
        super().__init__(f"closure offer item {item_id} revision {actual} != {expected}")
        self.item_id = item_id
        self.expected = expected
        self.actual = actual
