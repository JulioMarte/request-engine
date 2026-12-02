"""Record a third party's appointment change request and the holder's answer.

A third party (a spouse, a relative) has no authority over somebody else's
appointment, so asking changes nothing. The holder is asked through the holder's
own possession-verified contact point; only the holder's attested yes executes
the Booking command, and it does so with the holder's authority.
"""

from dataclasses import dataclass
from datetime import date, time
from typing import Protocol
from uuid import UUID

from request_engine.modules.requests.application.errors import ConsentRequestInvalid
from request_engine.modules.requests.contracts.third_party_consent import (
    PendingThirdPartyConsent,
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
    desired_local_date: date | None = None
    desired_local_time: time | None = None


@dataclass(frozen=True, slots=True)
class RequestConsentByHolderContactCommand:
    """E3: a third party names the holder's number and a day, never a Reservation id."""

    organization_id: UUID
    principal_id: UUID
    holder_contact: InboundContact
    requester_contact: InboundContact
    local_date: date
    action: ThirdPartyConsentAction
    requester_display_name: str
    idempotency_key: str
    expires_in_minutes: int
    offering_key: str | None = None
    desired_local_date: date | None = None
    desired_local_time: time | None = None
    reason: str | None = None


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

    async def request_by_holder_contact(
        self, command: RequestConsentByHolderContactCommand
    ) -> None: ...

    async def list_pending_for_holder(
        self, organization_id: UUID, holder_contact: InboundContact
    ) -> tuple[PendingThirdPartyConsent, ...]: ...


def validate_consent_request(command: RequestThirdPartyConsentCommand) -> None:
    if not command.idempotency_key:
        raise ConsentRequestInvalid("idempotency_key is required")
    if command.expected_reservation_revision <= 0:
        raise ConsentRequestInvalid("expected_reservation_revision must be positive")
    if not MIN_CONSENT_MINUTES <= command.expires_in_minutes <= MAX_CONSENT_MINUTES:
        raise ConsentRequestInvalid(
            f"expires_in_minutes must be between {MIN_CONSENT_MINUTES} and {MAX_CONSENT_MINUTES}"
        )
    _validate_action(
        command.action,
        has_option=command.option_id is not None,
        desired=(command.desired_local_date, command.desired_local_time),
    )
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


def _validate_action(
    action: ThirdPartyConsentAction,
    *,
    has_option: bool,
    desired: tuple[date | None, time | None],
) -> None:
    has_desired = desired != (None, None)
    if has_desired and None in desired:
        raise ConsentRequestInvalid("desired needs both local_date and local_time")
    if action is ThirdPartyConsentAction.RESCHEDULE and has_option == has_desired:
        raise ConsentRequestInvalid(
            "a reschedule needs exactly one of option_id or a desired local date and time"
        )
    if action is ThirdPartyConsentAction.CANCEL and (has_option or has_desired):
        raise ConsentRequestInvalid("a cancellation does not take a new time")


async def request_consent_by_holder_contact(
    handler: ThirdPartyConsentCommands, command: RequestConsentByHolderContactCommand
) -> None:
    if not command.idempotency_key:
        raise ConsentRequestInvalid("idempotency_key is required")
    if not MIN_CONSENT_MINUTES <= command.expires_in_minutes <= MAX_CONSENT_MINUTES:
        raise ConsentRequestInvalid(
            f"expires_in_minutes must be between {MIN_CONSENT_MINUTES} and {MAX_CONSENT_MINUTES}"
        )
    if not command.requester_display_name.strip():
        raise ConsentRequestInvalid("requester_display_name is required")
    _validate_action(
        command.action,
        has_option=False,
        desired=(command.desired_local_date, command.desired_local_time),
    )
    await handler.request_by_holder_contact(command)
