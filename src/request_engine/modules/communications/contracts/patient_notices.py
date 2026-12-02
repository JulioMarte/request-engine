"""Patient notices Communications derives from committed Booking/Catalog facts.

Purposes (closed vocabulary, organization channel policy per purpose):

* ``reservation_changed`` - the business moved the appointment
  (template ``reservation_changed.rescheduled``) or a closed day / provider block now
  covers it without cancelling it (template ``reservation_changed.day_closed``);
* ``reservation_cancelled`` - the business cancelled it (template
  ``reservation_cancelled``);
* ``follow_up_due`` - the per-service follow-up recall fell due after an attended
  visit (template ``follow_up_due``);
* ``appointment_no_show`` - the appointment was recorded as a no-show today: one
  blame-free offer of another date, WhatsApp unless the organization orders otherwise
  (template ``appointment_no_show``, owner decision 2026-11-30).

Changes made by the patient side never reach this port: the caller filters by the
lifecycle event's ``initiated_by`` before calling it.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from request_engine.modules.booking.contracts.closure_offers import ClosureOfferNoticeRequest
from request_engine.modules.booking.contracts.patient_notices import (
    FollowUpSource,
    ReservationNotice,
)

ClosureKind = Literal["location_closed", "resource_unavailable"]


@dataclass(frozen=True, slots=True)
class ClosureNotice:
    kind: ClosureKind
    closure_id: UUID
    start_at: datetime
    end_at: datetime
    # Closed patient-facing reason code (``catalog.contracts.patient_reasons``,
    # validated by the worker composition); None when the operator gave none.
    patient_reason: str | None = None


@dataclass(frozen=True, slots=True)
class PreviousSlot:
    start_at: datetime
    end_at: datetime
    location_id: UUID | None


class PatientNoticePort(Protocol):
    async def notify_business_reschedule(
        self,
        notice: ReservationNotice,
        *,
        previous: PreviousSlot,
        patient_reason: str | None = None,
    ) -> None:
        """``patient_reason``: closed code validated by the caller, or None."""
        ...

    async def notify_business_cancellation(
        self, notice: ReservationNotice, *, patient_reason: str | None = None
    ) -> None: ...

    async def notify_closure(
        self, affected: tuple[ReservationNotice, ...], *, closure: ClosureNotice
    ) -> None:
        """One notice per subject for every Reservation the closure covers."""
        ...

    async def notify_no_show(self, notice: ReservationNotice) -> None:
        """One same-day ``appointment_no_show`` rebook offer per appointment (owner
        decision 2026-11-30). The caller passes only a notice Booking says is due."""
        ...

    async def withdraw_closed_time_reminders(self, affected: tuple[ReservationNotice, ...]) -> None:
        """Cancel the not-yet-sent reminder / attendance tasks of the Reservations a
        closure covers (their later steps are refused at fire time, ``inside_closure``)."""
        ...

    async def schedule_follow_up(self, source: FollowUpSource) -> None: ...

    async def restore_follow_up(
        self, source: FollowUpSource, *, released_reservation_id: UUID
    ) -> None:
        """Re-create a visit's recall after its superseding Reservation was released."""
        ...

    async def withdraw_superseded_follow_ups(self, notice: ReservationNotice) -> None:
        """A confirmed Reservation of the same service cancels the pending recalls whose
        visit now has a later Reservation (``FollowUpRecallGuard`` definition)."""
        ...


class FollowUpRecallGuard(Protocol):
    """Dispatch-time re-check of a ``follow_up_due`` recall (Communications-owned port).

    Runs inside the dispatching Communications transaction; Booking implements it
    (``PostgresFollowUpRecallGuard``) and bootstrap wires it, so delivery code never
    imports Booking.
    """

    async def return_visit_pending(
        self, transaction: object, *, organization_id: UUID, visit_reservation_id: UUID
    ) -> bool:
        """True when the visit's subject holds a later confirmed, non-no-show
        Reservation of the same Offering (the recall is stale and must not be sent)."""
        ...


# Outbox fact when a patient notice of a quiet-hours ``expire`` purpose was dropped at
# dispatch (never sent): payload ``communication_task_id``, ``purpose``, ``source_kind``,
# ``source_id``. Queue withdraws a ``slot_offer_available`` offer nobody was told about
# (audit 2026-12-01), so its hold does not stay alive through the night.
NOTICE_DROPPED_IN_QUIET_HOURS_EVENT = "communication.notice_dropped_in_quiet_hours.v1"


class NoShowNoticeGuard(Protocol):
    """Dispatch-time re-check of a «no vino» rebook offer (Communications-owned port,
    audit 2026-12-01): ``appointment_no_show`` (Booking implements it) and
    ``queue_turn_no_show`` (Queue implements it); bootstrap wires one per purpose.

    Runs inside the dispatching Communications transaction before the first attempt.
    """

    async def no_show_notice_still_due(
        self, transaction: object, *, organization_id: UUID, source_id: UUID
    ) -> bool:
        """False when the visit is no longer a no-show today (cancelled, moved, checked
        in), a closure now covers it, or another visit is already planned: the offer is
        cancelled instead of sent."""
        ...


class AppointmentStepGuard(Protocol):
    """Fire-time re-check of an appointment notification step (Communications-owned
    port, N1): Booking implements it (``PostgresAppointmentStepGuard``) and bootstrap
    wires it, so Communications never imports Booking internals.

    It locks the Reservation row ``FOR UPDATE`` (the same root a cancel, reschedule or
    subject change locks first) and answers with a skip reason or None (still due).
    """

    async def appointment_step_refusal(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        reservation_id: UUID,
        start_at: datetime,
        subject_party_id: UUID,
        subject_changed_at: datetime | None,
    ) -> str | None:
        """``not_found``, ``not_confirmed``, ``moved`` (another start),
        ``subject_changed`` (another patient or a later change), ``started`` (the
        appointment already began), ``inside_closure`` (its time sits inside a closed
        day or a block of its professional and nobody resolved it as kept: the patient
        is being offered another day, so «le esperamos» would be false) or None."""
        ...


class ClosureOfferNoticePort(Protocol):
    """The closure offer notice (T4): one per closure and appointment (dedupe key), the
    held times in ``render_context.alternatives``; a pending generic ``day_closed``
    notice of the same closure for that patient is withdrawn. Returns the task id, or
    None when no channel may carry it (the item goes to the staff call list)."""

    async def notify_closure_offer(
        self, notice: ReservationNotice, request: ClosureOfferNoticeRequest
    ) -> UUID | None: ...
