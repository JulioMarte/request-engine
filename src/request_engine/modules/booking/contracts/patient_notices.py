"""Booking facts that patient notices need (business changes, closures, follow-up recall).

Booking owns Reservations, attendance and the effective per-service booking policy.
Communications decides whether and when to write to the patient; it reads these facts
through this contract only, never Booking tables.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from request_engine.modules.booking.contracts.lifecycle import ReservationLifecycleSnapshot


class NoticeFactsInvalid(Exception):
    """Booking facts a notice needs cannot be interpreted (closed ``code``, no PII).

    Raised instead of a Booking-internal error so a notice side effect can fail closed
    for itself without failing the Outbox fact that triggered it. Codes:
    ``booking_policy_invalid`` (the effective or frozen booking policy is malformed).
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ReservationNoticeContext:
    """What a notice text needs besides the Reservation snapshot itself."""

    offering_id: UUID
    offering_version_id: UUID
    offering_key: str
    service_name: str
    location_name: str | None
    # IANA zone of the Reservation's Location, else org default, else platform default.
    timezone: str
    # Display names of the Resources (professionals, rooms) the Reservation holds or,
    # once cancelled, last held.
    resource_names: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReservationNotice:
    snapshot: ReservationLifecycleSnapshot
    context: ReservationNoticeContext


@dataclass(frozen=True, slots=True)
class FollowUpSource:
    """An attended Reservation and the current follow-up rule of its service."""

    notice: ReservationNotice
    # Check-in time, else the completion of the served visit; None when not attended.
    attended_at: datetime | None
    # Current effective ``communications.follow_up_after_days`` of the OfferingVersion;
    # None means follow-up recall is off for the service.
    follow_up_after_days: int | None
    # The subject already holds another confirmed Reservation of the same Offering
    # starting after this one that was not recorded as a no-show (a return visit is
    # already booked, or already happened).
    has_later_reservation: bool


class ReservationNoticeReader(Protocol):
    async def get_notice(
        self, organization_id: UUID, reservation_id: UUID
    ) -> ReservationNotice | None: ...

    async def list_closure_affected(
        self,
        organization_id: UUID,
        *,
        location_id: UUID | None,
        resource_id: UUID | None,
        start_at: datetime,
        end_at: datetime,
    ) -> tuple[ReservationNotice, ...]:
        """Confirmed future Reservations overlapping a closed range of a Location/Resource."""
        ...

    async def get_follow_up_source(
        self, organization_id: UUID, reservation_id: UUID
    ) -> FollowUpSource | None:
        """Raises ``NoticeFactsInvalid`` when the booking policy is malformed."""
        ...

    async def get_follow_up_restore_source(
        self, organization_id: UUID, released_reservation_id: UUID
    ) -> FollowUpSource | None:
        """The visit whose recall a cancelled / no-show Reservation had superseded.

        The latest attended Reservation of the same subject and Offering that starts
        before the released one, with its current follow-up rule; None when there is
        none. Raises ``NoticeFactsInvalid`` when the booking policy is malformed.
        """
        ...

    async def get_no_show_notice(
        self, organization_id: UUID, reservation_id: UUID
    ) -> ReservationNotice | None:
        """The Reservation when a same-day rebook offer after its no-show is due (owner
        decision 2026-11-30): still ``confirmed`` with attendance ``no_show``, its start is
        today in its timezone, and it does not sit inside a closure in force (a closed day
        is never followed by «no le vimos»); no queue turn linked to it that was not
        cancelled (the turn tells it: one message per visit) and no later confirmed
        appointment of the patient (audit 2026-12-01). None otherwise."""
        ...

    async def reservation_for_queue_entry(
        self, organization_id: UUID, queue_entry_id: UUID
    ) -> UUID | None: ...
