"""A payment reminder Communications is asked to create or withdraw (design cobros §5).

Receivables decides what is due and when; Communications owns dedupe, channel policy,
quiet hours and dispatch. Composed by the worker entrypoint (no module imports the other).
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

PAYMENT_NOTICE_SOURCE_KIND = "ReceivableNotice"


@dataclass(frozen=True, slots=True)
class PaymentNoticeRequest:
    organization_id: UUID
    notice_id: UUID
    recipient_party_id: UUID
    purpose: str
    render_context: dict[str, object]
    expires_at: datetime


class PaymentNoticePort(Protocol):
    async def create_payment_notice(self, request: PaymentNoticeRequest) -> UUID | None:
        """The (possibly pre-existing) task id, or None when the purpose is off/unusable."""
        ...

    async def withdraw_payment_notices(
        self, organization_id: UUID, notice_ids: tuple[UUID, ...]
    ) -> int:
        """Cancel those notices' still-pending tasks; returns how many were cancelled."""
        ...
