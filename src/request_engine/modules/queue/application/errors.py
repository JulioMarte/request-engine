from datetime import date
from uuid import UUID


class QueueError(Exception):
    """Base class for semantic service-queue and waitlist errors."""


class QueueConfigurationConflict(QueueError):
    """Requested queue configuration conflicts with tenant-owned setup truth."""


class TenantReferenceNotUsable(QueueError):
    def __init__(self, reference_kind: str, reference_id: UUID) -> None:
        super().__init__(f"{reference_kind} reference is not usable for this tenant")
        self.reference_kind = reference_kind
        self.reference_id = reference_id


class SubjectAuthorityRequired(QueueError):
    def __init__(self, subject_party_id: UUID, scope_key: str) -> None:
        super().__init__(
            f"Principal is not authorized to act for Party {subject_party_id} in scope {scope_key}"
        )
        self.subject_party_id = subject_party_id
        self.scope_key = scope_key


class QueueNotFound(QueueError):
    def __init__(self, queue_id: UUID) -> None:
        super().__init__(f"ServiceQueue {queue_id} was not found")
        self.queue_id = queue_id


class QueueInactive(QueueError):
    def __init__(self, queue_id: UUID) -> None:
        super().__init__(f"ServiceQueue {queue_id} is inactive")
        self.queue_id = queue_id


class AlreadyInQueue(QueueError):
    def __init__(self, queue_id: UUID, subject_party_id: UUID) -> None:
        message = f"Party {subject_party_id} already has an active entry in queue {queue_id}"
        super().__init__(message)
        self.queue_id = queue_id
        self.subject_party_id = subject_party_id


class ReservationAlreadyServed(QueueError):
    """The reservation's visit already completed; it cannot be admitted again."""

    def __init__(self, reservation_id: UUID) -> None:
        super().__init__(f"Reservation {reservation_id} visit was already served")
        self.reservation_id = reservation_id


class ReservationNotToday(QueueError):
    """The appointment is on another civil day than the turn (every arrival is today).

    Dates are local to the queue's timezone (location, else organization, else platform default).
    """

    def __init__(self, reservation_id: UUID, reservation_date: date, service_date: date) -> None:
        super().__init__(
            f"Reservation {reservation_id} is on {reservation_date.isoformat()}, "
            f"not on the turn's day {service_date.isoformat()}"
        )
        self.reservation_id = reservation_id
        self.reservation_date = reservation_date
        self.service_date = service_date


class ActiveQueueEntryNotFound(QueueError):
    def __init__(self, queue_id: UUID, subject_party_id: UUID) -> None:
        message = f"Party {subject_party_id} has no cancellable entry in queue {queue_id}"
        super().__init__(message)
        self.queue_id = queue_id
        self.subject_party_id = subject_party_id


class QueueEntryNotFound(QueueError):
    def __init__(self, queue_id: UUID | None, entry_id: UUID) -> None:
        super().__init__(f"QueueEntry {entry_id} was not found in ServiceQueue {queue_id}")
        self.queue_id = queue_id
        self.entry_id = entry_id


class QueueEntryRevisionConflict(QueueError):
    def __init__(self, entry_id: UUID, expected: int, actual: int) -> None:
        super().__init__(
            f"QueueEntry {entry_id} revision conflict: expected {expected}, current {actual}"
        )
        self.entry_id = entry_id
        self.expected = expected
        self.actual = actual


class QueueEntryNotCancellable(QueueError):
    def __init__(self, entry_id: UUID, status: str) -> None:
        super().__init__(f"QueueEntry {entry_id} cannot be cancelled from status {status}")
        self.entry_id = entry_id
        self.status = status


class OfferingNotAvailableForWaitlist(QueueError):
    def __init__(self, offering_id: UUID) -> None:
        super().__init__(f"Offering {offering_id} is not available for waitlist")
        self.offering_id = offering_id


class AlreadyOnWaitlist(QueueError):
    def __init__(self, offering_id: UUID, subject_party_id: UUID) -> None:
        super().__init__(
            f"Party {subject_party_id} already has an active waitlist entry "
            f"for Offering {offering_id}"
        )
        self.offering_id = offering_id
        self.subject_party_id = subject_party_id


class WaitlistEntryNotFound(QueueError):
    def __init__(self, entry_id: UUID) -> None:
        super().__init__(f"WaitlistEntry {entry_id} was not found")
        self.entry_id = entry_id


class WaitlistEntryRevisionConflict(QueueError):
    def __init__(self, entry_id: UUID, expected: int, actual: int) -> None:
        super().__init__(
            f"WaitlistEntry {entry_id} revision conflict: expected {expected}, current {actual}"
        )
        self.entry_id = entry_id
        self.expected = expected
        self.actual = actual


class WaitlistEntryNotCancellable(QueueError):
    def __init__(self, entry_id: UUID, status: str) -> None:
        super().__init__(f"WaitlistEntry {entry_id} is not cancellable from status {status}")
        self.entry_id = entry_id
        self.status = status


class SlotOpportunitySourceConflict(QueueError):
    def __init__(self, source_event_id: UUID) -> None:
        super().__init__(
            f"source event {source_event_id} is already bound to a different SlotOpportunity"
        )
        self.source_event_id = source_event_id


class SlotOpportunityNotFound(QueueError):
    def __init__(self, opportunity_id: UUID) -> None:
        super().__init__(f"SlotOpportunity {opportunity_id} was not found")
        self.opportunity_id = opportunity_id


class SlotOpportunityNotOpen(QueueError):
    def __init__(self, opportunity_id: UUID, status: str) -> None:
        super().__init__(f"SlotOpportunity {opportunity_id} is not open: {status}")
        self.opportunity_id = opportunity_id


class SlotOfferNotFound(QueueError):
    def __init__(self, slot_offer_id: UUID) -> None:
        super().__init__(f"SlotOffer {slot_offer_id} was not found")
        self.slot_offer_id = slot_offer_id


class SlotOfferRevisionConflict(QueueError):
    def __init__(self, slot_offer_id: UUID, expected: int, actual: int) -> None:
        super().__init__(
            f"SlotOffer {slot_offer_id} revision conflict: expected {expected}, current {actual}"
        )
        self.slot_offer_id = slot_offer_id
        self.expected = expected
        self.actual = actual


class SlotOfferNotActionable(QueueError):
    def __init__(self, slot_offer_id: UUID, status: str) -> None:
        super().__init__(f"SlotOffer {slot_offer_id} is not actionable from status {status}")
        self.slot_offer_id = slot_offer_id
        self.status = status


class SlotOfferExpired(QueueError):
    def __init__(self, slot_offer_id: UUID) -> None:
        super().__init__(f"SlotOffer {slot_offer_id} has expired")
        self.slot_offer_id = slot_offer_id


class ServiceQueueRevisionConflict(QueueError):
    def __init__(self, queue_id: UUID, expected: int, actual: int) -> None:
        super().__init__(
            f"ServiceQueue {queue_id} revision conflict: expected {expected}, current {actual}"
        )
        self.queue_id = queue_id
        self.expected = expected
        self.actual = actual


class ServiceQueueStateUnchanged(QueueError):
    def __init__(self, queue_id: UUID, active: bool) -> None:
        state = "active" if active else "inactive"
        super().__init__(f"ServiceQueue {queue_id} is already {state}")
        self.queue_id = queue_id
        self.active = active


class QueueDisplayCodeTaken(QueueError):
    """Another active queue of the organization already shows this display code."""

    def __init__(self, queue_id: UUID, display_code: str) -> None:
        super().__init__(f"display code {display_code} is used by another active queue")
        self.queue_id = queue_id
        self.display_code = display_code


class ServiceQueueHasActiveEntries(QueueError):
    """Closing is refused while subjects are still waiting, called or being served."""

    def __init__(self, queue_id: UUID, waiting: int, called: int, serving: int) -> None:
        super().__init__(
            f"ServiceQueue {queue_id} still has active entries "
            f"(waiting={waiting}, called={called}, serving={serving})"
        )
        self.queue_id = queue_id
        self.waiting = waiting
        self.called = called
        self.serving = serving


class QueueTurnNotAdmissible(QueueError):
    """A turn cannot be issued (policy, opening time, caps, day or session).

    ``details`` carries the closed context of the reason (``max_date``, ``cap``,
    ``queue_session_id``, ``service_date``); never another patient's data.
    """

    REASONS = frozenset(
        {
            "remote_turns_disabled",
            "remote_turns_not_open_yet",
            "remote_turns_closed_for_today",
            "daily_cap_reached",
            "remote_cap_reached",
            "contact_ticket_cap_reached",
            # ADR 0030: later days and sessions.
            "future_day_not_supported",
            "beyond_advance_days",
            "past_day",
            "day_closed",
            "session_cap_reached",
            "session_closed_for_today",
            "session_not_on_day",
            "on_site_requires_today",
        }
    )
    # Refusals counted for the owner metrics (queue_metrics_read).
    COUNTED = frozenset(
        {
            "daily_cap_reached",
            "remote_cap_reached",
            "session_cap_reached",
            "future_day_not_supported",
            "beyond_advance_days",
            "contact_ticket_cap_reached",
        }
    )

    def __init__(
        self,
        queue_id: UUID,
        reason: str,
        *,
        opens_at: str | None = None,
        details: dict[str, object] | None = None,
    ) -> None:
        if reason not in self.REASONS:
            raise ValueError(f"unknown turn admission reason {reason}")
        super().__init__(f"queue {queue_id} cannot issue the turn: {reason}")
        self.queue_id = queue_id
        self.reason = reason
        self.opens_at = opens_at
        self.details = dict(details or {})


class QueueEntryNotArrivable(QueueError):
    """Only a waiting or called remote turn of today can record the client's arrival."""

    def __init__(self, entry_id: UUID, status: str) -> None:
        super().__init__(f"QueueEntry {entry_id} cannot record an arrival in status {status}")
        self.entry_id = entry_id
        self.status = status


class QueuePolicyRevisionConflict(QueueError):
    def __init__(self, queue_id: UUID, expected: int, actual: int) -> None:
        super().__init__(f"queue {queue_id} policy changed since it was read")
        self.queue_id = queue_id
        self.expected = expected
        self.actual = actual
