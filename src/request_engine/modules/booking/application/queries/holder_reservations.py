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
class HolderLastVisit:
    """The most recent attended visit per (subject, service) the sender may see.

    Attended = checked in, else the served visit completed; ``visited_at`` is that time.
    """

    reservation_id: UUID
    visited_at: datetime
    offering_id: UUID
    offering_version_id: UUID
    offering_key: str
    offering_display_name: str
    subject_party_id: UUID
    subject_display_name: str
    location_id: UUID | None
    authority_mode: str


@dataclass(frozen=True, slots=True)
class HolderOverview:
    upcoming: tuple[HolderReservation, ...]
    last_visits: tuple[HolderLastVisit, ...]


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

    async def list_holder_last_visits(
        self, organization_id: UUID, sender: InboundContact, *, limit: int
    ) -> tuple[HolderLastVisit, ...]: ...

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


async def read_holder_overview(
    reader: HolderReservationReader, query: ListHolderReservationsQuery
) -> HolderOverview:
    """Upcoming appointments (same rules as list_mine) plus the last visit per service."""

    upcoming = await list_holder_reservations(reader, query)
    last_visits = await reader.list_holder_last_visits(
        query.organization_id, query.sender, limit=query.limit
    )
    return HolderOverview(upcoming=upcoming, last_visits=last_visits)
