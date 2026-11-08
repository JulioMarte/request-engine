"""Patient notices Communications derives from committed Booking/Catalog facts.

Purposes (closed vocabulary, organization channel policy per purpose):

* ``reservation_changed`` - the business moved the appointment
  (template ``reservation_changed.rescheduled``) or a closed day / provider block now
  covers it without cancelling it (template ``reservation_changed.day_closed``);
* ``reservation_cancelled`` - the business cancelled it (template
  ``reservation_cancelled``);
* ``follow_up_due`` - the per-service follow-up recall fell due after an attended
  visit (template ``follow_up_due``).

Changes made by the patient side never reach this port: the caller filters by the
lifecycle event's ``initiated_by`` before calling it.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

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


@dataclass(frozen=True, slots=True)
class PreviousSlot:
    start_at: datetime
    end_at: datetime
    location_id: UUID | None


class PatientNoticePort(Protocol):
    async def notify_business_reschedule(
        self, notice: ReservationNotice, *, previous: PreviousSlot
    ) -> None: ...

    async def notify_business_cancellation(self, notice: ReservationNotice) -> None: ...

    async def notify_closure(
        self, notice: ReservationNotice, *, closure: ClosureNotice
    ) -> None: ...

    async def schedule_follow_up(self, source: FollowUpSource) -> None: ...

    async def withdraw_superseded_follow_ups(self, notice: ReservationNotice) -> None:
        """A newly confirmed Reservation of the same service cancels pending recalls."""
        ...
