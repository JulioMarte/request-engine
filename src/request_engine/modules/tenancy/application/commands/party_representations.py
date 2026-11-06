"""`parties.manage_representations` application commands (F1 third-party identity).

A client-to-client Representation lets a representative Party act for the
represented holder with exact scopes only, always expires (no later than 19
years after it starts) and is recorded by staff. One row is stored per scope.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from request_engine.modules.tenancy.application.commands.party_contact_possession import (
    require_bounded_text,
)
from request_engine.modules.tenancy.application.errors import PartyAuthorityInputInvalid
from request_engine.modules.tenancy.contracts.party_links import (
    PartyRepresentation,
    PartyRepresentationAuthorityKind,
    PartyRepresentationGrantSource,
    PartyRepresentationScope,
)


@dataclass(frozen=True, slots=True)
class GrantPartyRepresentationCommand:
    organization_id: UUID
    principal_id: UUID
    represented_party_id: UUID
    representative_party_id: UUID
    scopes: tuple[PartyRepresentationScope, ...]
    authority_kind: PartyRepresentationAuthorityKind
    grant_source: PartyRepresentationGrantSource
    provenance_reference: str
    valid_until: datetime
    relationship_id: UUID | None
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class RevokePartyRepresentationCommand:
    organization_id: UUID
    principal_id: UUID
    represented_party_id: UUID
    representation_id: UUID
    reason: str
    idempotency_key: str


class PartyRepresentationHandler(Protocol):
    async def grant_party_representation(
        self, command: GrantPartyRepresentationCommand
    ) -> tuple[PartyRepresentation, ...]: ...

    async def revoke_party_representation(
        self, command: RevokePartyRepresentationCommand
    ) -> PartyRepresentation: ...


async def grant_party_representation(
    handler: PartyRepresentationHandler, command: GrantPartyRepresentationCommand
) -> tuple[PartyRepresentation, ...]:
    if not command.idempotency_key:
        raise PartyAuthorityInputInvalid("idempotency_key is required")
    if command.representative_party_id == command.represented_party_id:
        raise PartyAuthorityInputInvalid("a Party cannot represent itself")
    if not 1 <= len(command.scopes) <= len(PartyRepresentationScope):
        raise PartyAuthorityInputInvalid("scopes must name one or two appointment scopes")
    if len(set(command.scopes)) != len(command.scopes):
        raise PartyAuthorityInputInvalid("scopes must be unique")
    if command.valid_until.tzinfo is None:
        raise PartyAuthorityInputInvalid("valid_until must carry a timezone")
    require_bounded_text(command.provenance_reference, "provenance_reference")
    return await handler.grant_party_representation(command)


async def revoke_party_representation(
    handler: PartyRepresentationHandler, command: RevokePartyRepresentationCommand
) -> PartyRepresentation:
    if not command.idempotency_key:
        raise PartyAuthorityInputInvalid("idempotency_key is required")
    require_bounded_text(command.reason, "reason")
    return await handler.revoke_party_representation(command)
