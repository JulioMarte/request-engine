"""`parties.verify_contact_possession` application commands (F1 third-party identity).

Possession is staff-attested proof that a Party holds one of its own contact
points. It is distinct from `verified` (which only means an operator entered
the value) and it is what lets an inbound contact act as appointment authority.
"""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.tenancy.application.errors import PartyAuthorityInputInvalid
from request_engine.modules.tenancy.contracts.party_registry import PartyContactPoint

_MAX_TEXT = 500


@dataclass(frozen=True, slots=True)
class VerifyContactPossessionCommand:
    organization_id: UUID
    principal_id: UUID
    party_id: UUID
    contact_point_id: UUID
    provenance_reference: str
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class WithdrawContactPossessionCommand:
    organization_id: UUID
    principal_id: UUID
    party_id: UUID
    contact_point_id: UUID
    reason: str
    idempotency_key: str


class ContactPossessionHandler(Protocol):
    async def verify_contact_possession(
        self, command: VerifyContactPossessionCommand
    ) -> PartyContactPoint: ...

    async def withdraw_contact_possession(
        self, command: WithdrawContactPossessionCommand
    ) -> PartyContactPoint: ...


def require_bounded_text(value: str, field: str) -> None:
    """Reject blank or oversized free-text provenance/reason fields."""

    if not value.strip() or len(value.strip()) > _MAX_TEXT:
        raise PartyAuthorityInputInvalid(f"{field} must be 1..{_MAX_TEXT} non-blank characters")


async def verify_contact_possession(
    handler: ContactPossessionHandler, command: VerifyContactPossessionCommand
) -> PartyContactPoint:
    if not command.idempotency_key:
        raise PartyAuthorityInputInvalid("idempotency_key is required")
    require_bounded_text(command.provenance_reference, "provenance_reference")
    return await handler.verify_contact_possession(command)


async def withdraw_contact_possession(
    handler: ContactPossessionHandler, command: WithdrawContactPossessionCommand
) -> PartyContactPoint:
    if not command.idempotency_key:
        raise PartyAuthorityInputInvalid("idempotency_key is required")
    require_bounded_text(command.reason, "reason")
    return await handler.withdraw_contact_possession(command)
