"""«Still due?» for appointment notification steps (``SubjectDueCheck``, N1).

* ``Reservation`` (program ``appointments.reminders``): the generation is the
  appointment's start and subject (``appointment_generation``); Booking's
  ``AppointmentStepGuard`` locks the Reservation and refuses a step of a cancelled,
  moved, re-assigned or already started appointment.
* ``ReservationFollowUp`` (program ``appointments.follow_up``): Booking's single
  "return visit pending" definition (``FollowUpRecallGuard``); a pending return visit
  skips the recall ``follow_up_superseded`` (the dispatch-time re-check stays too).
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from request_engine.modules.communications.contracts.notification_programs import DueVerdict
from request_engine.modules.communications.contracts.patient_notices import (
    AppointmentStepGuard,
    FollowUpRecallGuard,
)

RESERVATION_SOURCE_KIND = "Reservation"
FOLLOW_UP_SOURCE_KIND = "ReservationFollowUp"
REMINDERS_PROGRAM = "appointments.reminders"
FOLLOW_UP_PROGRAM = "appointments.follow_up"


def appointment_generation(
    start_at: datetime, subject_party_id: UUID, subject_changed_at: datetime | None
) -> str:
    changed = subject_changed_at.isoformat() if subject_changed_at is not None else "-"
    return f"{start_at.isoformat()}|{subject_party_id}|{changed}"


def _parse_generation(generation: str) -> tuple[datetime, UUID, datetime | None] | None:
    try:
        start, subject, changed = generation.split("|")
        return (
            datetime.fromisoformat(start),
            UUID(subject),
            None if changed == "-" else datetime.fromisoformat(changed),
        )
    except ValueError:
        return None


class ReservationStepDueCheck:
    def __init__(self, guard: AppointmentStepGuard) -> None:
        self._guard = guard

    async def still_due(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        source_id: UUID,
        generation: str,
        purpose: str,
    ) -> DueVerdict:
        del purpose
        parsed = _parse_generation(generation)
        if parsed is None:
            return DueVerdict("superseded")
        start_at, subject, changed = parsed
        reason = await self._guard.appointment_step_refusal(
            transaction,
            organization_id=organization_id,
            reservation_id=source_id,
            start_at=start_at,
            subject_party_id=subject,
            subject_changed_at=changed,
        )
        return DueVerdict(reason)


class FollowUpStepDueCheck:
    def __init__(self, guard: FollowUpRecallGuard) -> None:
        self._guard = guard

    async def still_due(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        source_id: UUID,
        generation: str,
        purpose: str,
    ) -> DueVerdict:
        del generation, purpose
        pending = await self._guard.return_visit_pending(
            transaction, organization_id=organization_id, visit_reservation_id=source_id
        )
        return DueVerdict("follow_up_superseded" if pending else None)
