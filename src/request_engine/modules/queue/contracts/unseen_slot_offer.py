"""Withdraw a waitlist offer whose notice was dropped inside the quiet hours.

Audit 2026-12-01: Communications never sends ``slot_offer_available`` inside the
organization's quiet window (purpose ``expire``); when a late dispatch drops it, nobody was
told, so the offer must not keep its hold. The worker composes Communications' Outbox fact
with this Queue port: the offer ends ``cancelled``, its hold is released at once and the
same candidate stays first for the next offer, which the quiet-hours rule issues after
the window. An offer no longer ``offered`` is left as it is (None).
"""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.queue.contracts.waitlist import SlotOfferResolution


@dataclass(frozen=True, slots=True)
class WithdrawUnseenSlotOfferCommand:
    organization_id: UUID
    principal_id: UUID
    slot_offer_id: UUID
    idempotency_key: str

    def __post_init__(self) -> None:
        if not self.idempotency_key:
            raise ValueError("idempotency_key is required")


class UnseenSlotOfferPort(Protocol):
    async def withdraw_unseen_slot_offer(
        self, command: WithdrawUnseenSlotOfferCommand
    ) -> SlotOfferResolution | None: ...
