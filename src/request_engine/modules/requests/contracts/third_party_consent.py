"""Third-party consent envelope: a change somebody asked for, pending the holder's yes."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID


class ThirdPartyConsentStatus(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    EXPIRED = "expired"
    EXECUTED = "executed"
    EXECUTION_FAILED = "execution_failed"


class ThirdPartyConsentAction(StrEnum):
    CANCEL = "cancel"
    RESCHEDULE = "reschedule"


@dataclass(frozen=True, slots=True)
class ThirdPartyConsentRequest:
    id: UUID
    reservation_id: UUID
    holder_party_id: UUID
    requester_party_id: UUID | None
    requester_display_name: str | None
    action: ThirdPartyConsentAction
    status: ThirdPartyConsentStatus
    expires_at: datetime
    revision: int
    created_at: datetime
    responded_at: datetime | None
    completed_at: datetime | None
    outcome_code: str | None
    outcome_reservation_revision: int | None


class ThirdPartyConsentNotificationPort(Protocol):
    """Communications-owned intent created inside the consent request transaction."""

    async def create_third_party_consent_notification(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        consent_request_id: UUID,
        holder_party_id: UUID,
        holder_contact_point_id: UUID,
        render_context: dict[str, object],
        expires_at: datetime,
    ) -> UUID: ...
