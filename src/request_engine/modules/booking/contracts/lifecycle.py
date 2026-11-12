from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class ReservationNotificationPlan:
    confirmation: bool
    reminders_before_minutes: tuple[int, ...]
    attendance_confirmation_required: bool
    attendance_request_before_minutes: int | None
    channel_policy: dict[str, object]


@dataclass(frozen=True, slots=True)
class ReservationLifecycleSnapshot:
    organization_id: UUID
    reservation_id: UUID
    offering_version_id: UUID
    subject_party_id: UUID
    location_id: UUID | None
    start_at: datetime
    end_at: datetime
    status: str
    revision: int
    no_show_after_minutes: int | None
    notification_plan: ReservationNotificationPlan
    # IANA zone of the Reservation's Location, else the organization default, else UTC
    # (communications uses it for patient quiet hours).
    timezone: str | None = None
    # When staff last moved the appointment to another patient (None = never). Reminder
    # intents of a changed subject are keyed by it so they follow the new patient.
    subject_changed_at: datetime | None = None
    # How the appointment was booked, from the Reservation's immutable booking contact:
    # "inbound_contact" when the booking command carried an admitted
    # ``X-RE-Inbound-Contact`` (that contact is ``booked_by_contact_*``, canonical form
    # as a ContactPoint's normalized value), else "business" (staff panel, owner or
    # agent tool without the header, waitlist offer acceptance, integrations; the
    # engine does not persist which).
    booked_via: str = "business"
    booked_by_contact_channel: str | None = None
    booked_by_contact_value: str | None = None


@dataclass(frozen=True, slots=True)
class ReleasedReservationSlot:
    organization_id: UUID
    reservation_id: UUID
    offering_version_id: UUID
    location_id: UUID | None
    start_at: datetime
    end_at: datetime
    recovery_enabled: bool
    minimum_lead_minutes: int


class ReservationLifecycleReader(Protocol):
    async def get_lifecycle_snapshot(
        self,
        organization_id: UUID,
        reservation_id: UUID,
    ) -> ReservationLifecycleSnapshot | None: ...

    async def get_released_slot(
        self,
        organization_id: UUID,
        reservation_id: UUID,
        *,
        event_type: str,
        released_start_at: datetime | None = None,
        released_end_at: datetime | None = None,
        released_location_id: UUID | None = None,
    ) -> ReleasedReservationSlot | None: ...


class ReservationLifecycleSchedulingPort(Protocol):
    async def reconcile_reservation_schedule(
        self,
        snapshot: ReservationLifecycleSnapshot,
        *,
        source_event_id: UUID,
    ) -> None: ...

    async def cancel_reservation_schedule(
        self,
        organization_id: UUID,
        reservation_id: UUID,
    ) -> None: ...
