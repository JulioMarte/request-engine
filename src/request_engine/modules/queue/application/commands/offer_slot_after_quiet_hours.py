from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.queue.contracts.waitlist import SlotOffer


@dataclass(frozen=True, slots=True)
class OfferSlotAfterQuietHoursCommand:
    """Issue the offer of a freed time that quiet hours deferred (ScheduledAction work)."""

    organization_id: UUID
    principal_id: UUID
    slot_opportunity_id: UUID
    offer_window_seconds: int
    idempotency_key: str
    scheduled_action_id: UUID
    scheduled_action_claim_token: UUID


class OfferSlotAfterQuietHoursExecutor(Protocol):
    async def offer_slot_after_quiet_hours(
        self,
        command: OfferSlotAfterQuietHoursCommand,
    ) -> SlotOffer | None: ...


async def offer_slot_after_quiet_hours(
    executor: OfferSlotAfterQuietHoursExecutor,
    command: OfferSlotAfterQuietHoursCommand,
) -> SlotOffer | None:
    if not command.idempotency_key:
        raise ValueError("idempotency_key is required")
    if command.offer_window_seconds <= 0:
        raise ValueError("offer_window_seconds must be positive")
    return await executor.offer_slot_after_quiet_hours(command)
