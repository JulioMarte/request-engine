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


@dataclass(frozen=True, slots=True)
class PendingThirdPartyConsent:
    """What the holder is asked to decide (E4); never shown to the requester."""

    id: UUID
    revision: int
    action: ThirdPartyConsentAction
    requester_display_name: str | None
    reservation_id: UUID
    appointment_start_at: datetime
    offering_display_name: str
    proposed_start_at: datetime | None
    desired_local_date: str | None
    desired_local_time: str | None
    expires_at: datetime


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


@dataclass(frozen=True, slots=True)
class UnansweredThirdPartyConsent:
    """A request the holder never answered, for staff follow-up (HUMAN staff only).

    Shows staff who asked (name and attested number) so they can call; the requester
    was only ever told that the holder would be asked.
    """

    id: UUID
    revision: int
    action: ThirdPartyConsentAction
    requester_display_name: str | None
    requester_contact_channel: str | None
    requester_contact_value: str | None
    holder_party_id: UUID
    holder_display_name: str
    reservation_id: UUID
    appointment_start_at: datetime | None
    appointment_status: str | None
    offering_display_name: str | None
    proposed_start_at: datetime | None
    desired_local_date: str | None
    desired_local_time: str | None
    expires_at: datetime
    created_at: datetime
    staff_reviewed_at: datetime | None
    staff_review_note: str | None
