"""Staff follow-up of third-party requests nobody answered (owner decision 2026-11-10).

A request the holder does not answer expires at min(24 h, the appointment start) and
then goes to staff, who decide by phone or in person and leave a note. Listing and
reviewing are HUMAN staff work: the patient-facing assistant never sees who asked
whom about which appointment.
"""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.requests.application.errors import ConsentRequestInvalid
from request_engine.modules.requests.contracts.third_party_consent import (
    UnansweredThirdPartyConsent,
)

MAX_UNANSWERED_LIMIT = 100
MAX_REVIEW_NOTE = 500


@dataclass(frozen=True, slots=True)
class ListUnansweredConsentsQuery:
    organization_id: UUID
    limit: int = 50


@dataclass(frozen=True, slots=True)
class ReviewUnansweredConsentCommand:
    organization_id: UUID
    principal_id: UUID
    consent_request_id: UUID
    expected_revision: int
    note: str
    idempotency_key: str


class ThirdPartyConsentReview(Protocol):
    async def list_unanswered(
        self, query: ListUnansweredConsentsQuery
    ) -> tuple[UnansweredThirdPartyConsent, ...]: ...

    async def review(
        self, command: ReviewUnansweredConsentCommand
    ) -> UnansweredThirdPartyConsent: ...


async def list_unanswered_consents(
    reader: ThirdPartyConsentReview, query: ListUnansweredConsentsQuery
) -> tuple[UnansweredThirdPartyConsent, ...]:
    if not 1 <= query.limit <= MAX_UNANSWERED_LIMIT:
        raise ConsentRequestInvalid(f"limit must be between 1 and {MAX_UNANSWERED_LIMIT}")
    return await reader.list_unanswered(query)


async def review_unanswered_consent(
    handler: ThirdPartyConsentReview, command: ReviewUnansweredConsentCommand
) -> UnansweredThirdPartyConsent:
    if not command.idempotency_key:
        raise ConsentRequestInvalid("idempotency_key is required")
    if command.expected_revision <= 0:
        raise ConsentRequestInvalid("expected_revision must be positive")
    note = command.note.strip()
    if not 1 <= len(note) <= MAX_REVIEW_NOTE:
        raise ConsentRequestInvalid(f"note must have 1 to {MAX_REVIEW_NOTE} characters")
    return await handler.review(
        ReviewUnansweredConsentCommand(
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            consent_request_id=command.consent_request_id,
            expected_revision=command.expected_revision,
            note=note,
            idempotency_key=command.idempotency_key,
        )
    )
