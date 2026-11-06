"""Reservations the attested sender may manage, as a holder's secretary would see them.

The sender is the channel-attested inbound contact (``X-RE-Inbound-Contact``), never a
caller-chosen Party. A Reservation is visible when the sender currently possesses the
subject's own number (``holder_contact``), represents the subject through an active
``appointments.manage`` client-to-client Representation (``party_representation``) or
booked it from that same number (``booked_by``).
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from uuid import UUID

from request_engine.platform.security.inbound_contact import InboundContact

MAX_HOLDER_WINDOW = timedelta(days=182)
MAX_HOLDER_LIMIT = 50


@dataclass(frozen=True, slots=True)
class HolderReservation:
    reservation_id: UUID
    revision: int
    status: str
    start_at: datetime
    end_at: datetime
    offering_version_id: UUID
    offering_key: str
    offering_display_name: str
    subject_party_id: UUID
    subject_display_name: str
    location_id: UUID | None
    authority_mode: str


@dataclass(frozen=True, slots=True)
class ListHolderReservationsQuery:
    organization_id: UUID
    sender: InboundContact
    window_start: datetime
    window_end: datetime
    limit: int = 20


class HolderReservationReader(Protocol):
    async def list_holder_reservations(
        self, query: ListHolderReservationsQuery
    ) -> tuple[HolderReservation, ...]: ...

    async def sender_may_manage(
        self, organization_id: UUID, sender: InboundContact, reservation_id: UUID
    ) -> bool: ...


async def list_holder_reservations(
    reader: HolderReservationReader, query: ListHolderReservationsQuery
) -> tuple[HolderReservation, ...]:
    if query.window_start.tzinfo is None or query.window_end.tzinfo is None:
        raise ValueError("window_start and window_end must include a timezone")
    if query.window_end <= query.window_start:
        raise ValueError("window_end must be after window_start")
    if query.window_end - query.window_start > MAX_HOLDER_WINDOW:
        raise ValueError("the window cannot exceed 182 days")
    if not 1 <= query.limit <= MAX_HOLDER_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_HOLDER_LIMIT}")
    return await reader.list_holder_reservations(query)
