"""The attested holder's active waitlist entries and open slot offers (E9)."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from request_engine.platform.security.inbound_contact import InboundContact

MAX_HOLDER_WAITLIST_ENTRIES = 50


@dataclass(frozen=True, slots=True)
class HolderSlotOffer:
    slot_offer_id: UUID
    revision: int
    expires_at: datetime
    start_at: datetime
    end_at: datetime
    location_id: UUID | None


@dataclass(frozen=True, slots=True)
class HolderWaitlistEntry:
    waitlist_entry_id: UUID
    revision: int
    status: str
    offering_id: UUID
    offering_key: str
    offering_display_name: str
    subject_party_id: UUID
    subject_display_name: str
    location_id: UUID | None
    earliest_start: datetime | None
    latest_start: datetime | None
    offers: tuple[HolderSlotOffer, ...]


class HolderWaitlistReader(Protocol):
    async def list_holder_waitlist(
        self, organization_id: UUID, sender: InboundContact
    ) -> tuple[HolderWaitlistEntry, ...]: ...
