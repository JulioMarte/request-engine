"""Record a third party's appointment change request and the holder's answer.

A third party (a spouse, a relative) has no authority over somebody else's
appointment, so asking changes nothing. The holder is asked through the holder's
own possession-verified contact point; only the holder's attested yes executes
the Booking command, and it does so with the holder's authority.
"""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.requests.application.errors import ConsentRequestInvalid
from request_engine.modules.requests.contracts.third_party_consent import (
    ThirdPartyConsentAction,
    ThirdPartyConsentRequest,
)
from request_engine.platform.security.inbound_contact import InboundContact

MIN_CONSENT_MINUTES = 15
MAX_CONSENT_MINUTES = 7 * 24 * 60


@dataclass(frozen=True, slots=True)
class RequestThirdPartyConsentCommand:
    organization_id: UUID
    principal_id: UUID
    reservation_id: UUID
    expected_reservation_revision: int
    action: ThirdPartyConsentAction
    idempotency_key: str
    expires_in_minutes: int
    option_id: str | None = None
    reason: str | None = None
    requester_display_name: str | None = None
    requester_contact: InboundContact | None = None


@dataclass(frozen=True, slots=True)
class RespondThirdPartyConsentCommand:
    organization_id: UUID
    principal_id: UUID
    consent_request_id: UUID
    expected_revision: int
    accepted: bool
    holder_contact: InboundContact
    idempotency_key: str


class ThirdPartyConsentCommands(Protocol):
    async def request_consent(
        self, command: RequestThirdPartyConsentCommand
    ) -> ThirdPartyConsentRequest: ...

    async def respond(
        self, command: RespondThirdPartyConsentCommand
    ) -> ThirdPartyConsentRequest: ...

    async def read(
        self, organization_id: UUID, consent_request_id: UUID
    ) -> ThirdPartyConsentRequest | None: ...


def validate_consent_request(command: RequestThirdPartyConsentCommand) -> None:
    if not command.idempotency_key:
        raise ConsentRequestInvalid("idempotency_key is required")
    if command.expected_reservation_revision <= 0:
        raise ConsentRequestInvalid("expected_reservation_revision must be positive")
    if not MIN_CONSENT_MINUTES <= command.expires_in_minutes <= MAX_CONSENT_MINUTES:
        raise ConsentRequestInvalid(
            f"expires_in_minutes must be between {MIN_CONSENT_MINUTES} and {MAX_CONSENT_MINUTES}"
        )
    if command.action is ThirdPartyConsentAction.RESCHEDULE and not command.option_id:
        raise ConsentRequestInvalid("a reschedule needs the option_id of the proposed slot")
    if command.action is ThirdPartyConsentAction.CANCEL and command.option_id is not None:
        raise ConsentRequestInvalid("a cancellation does not take an option_id")
    if command.requester_contact is None and command.requester_display_name is None:
        raise ConsentRequestInvalid(
            "say who asked: an attested inbound contact or a requester_display_name"
        )


async def request_third_party_consent(
    handler: ThirdPartyConsentCommands, command: RequestThirdPartyConsentCommand
) -> ThirdPartyConsentRequest:
    validate_consent_request(command)
    return await handler.request_consent(command)


async def respond_third_party_consent(
    handler: ThirdPartyConsentCommands, command: RespondThirdPartyConsentCommand
) -> ThirdPartyConsentRequest:
    if not command.idempotency_key:
        raise ConsentRequestInvalid("idempotency_key is required")
    if command.expected_revision <= 0:
        raise ConsentRequestInvalid("expected_revision must be positive")
    return await handler.respond(command)
