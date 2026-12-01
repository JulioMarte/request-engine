from datetime import datetime
from typing import Protocol
from uuid import UUID


class SlotOfferNotificationPort(Protocol):
    """Durably record notification intent inside the caller transaction.

    Implementations may persist communications state, but must not perform provider
    network I/O before the surrounding authoritative transaction commits.
    """

    async def slot_offer_notifications_enabled(
        self,
        transaction: object,
        *,
        organization_id: UUID,
    ) -> bool:
        """False when the organization switched slot-offer notices off.

        An offer the candidate is never told about would only hold capacity, so the
        caller issues no offer instead of failing (worker and patient decline paths).
        """
        ...

    async def slot_offer_quiet_window_end(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        timezone: str | None,
        at: datetime,
    ) -> datetime | None:
        """The end of the organization's patient quiet window when ``at`` falls inside it
        (``timezone`` is the slot's local clock), else None. An offer is never sent
        inside the window (audit 2026-12-01): the caller defers or skips it."""
        ...

    async def create_slot_offer_notification(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        recipient_party_id: UUID,
        slot_offer_id: UUID,
        slot_opportunity_id: UUID,
        start_at: datetime,
        end_at: datetime,
        expires_at: datetime,
        timezone: str | None = None,
    ) -> UUID: ...

    async def cancel_slot_offer_notification(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        slot_offer_id: UUID,
    ) -> None: ...
