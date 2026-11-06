"""`parties.manage_relationships` application commands (F1 third-party identity).

A relationship states that `related_party_id` IS `<kind>` OF `party_id`. It is
informative only: nothing reads a relationship as authority.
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
    PartyRelationship,
    PartyRelationshipKind,
    PartyRelationshipSource,
)


@dataclass(frozen=True, slots=True)
class RecordPartyRelationshipCommand:
    organization_id: UUID
    principal_id: UUID
    party_id: UUID
    related_party_id: UUID
    kind: PartyRelationshipKind
    source: PartyRelationshipSource
    provenance_reference: str
    valid_until: datetime | None
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class RevokePartyRelationshipCommand:
    organization_id: UUID
    principal_id: UUID
    party_id: UUID
    relationship_id: UUID
    reason: str
    idempotency_key: str


class PartyRelationshipHandler(Protocol):
    async def record_party_relationship(
        self, command: RecordPartyRelationshipCommand
    ) -> PartyRelationship: ...

    async def revoke_party_relationship(
        self, command: RevokePartyRelationshipCommand
    ) -> PartyRelationship: ...


async def record_party_relationship(
    handler: PartyRelationshipHandler, command: RecordPartyRelationshipCommand
) -> PartyRelationship:
    if not command.idempotency_key:
        raise PartyAuthorityInputInvalid("idempotency_key is required")
    if command.related_party_id == command.party_id:
        raise PartyAuthorityInputInvalid("a relationship links two distinct Parties")
    if command.valid_until is not None and command.valid_until.tzinfo is None:
        raise PartyAuthorityInputInvalid("valid_until must carry a timezone")
    require_bounded_text(command.provenance_reference, "provenance_reference")
    return await handler.record_party_relationship(command)


async def revoke_party_relationship(
    handler: PartyRelationshipHandler, command: RevokePartyRelationshipCommand
) -> PartyRelationship:
    if not command.idempotency_key:
        raise PartyAuthorityInputInvalid("idempotency_key is required")
    require_bounded_text(command.reason, "reason")
    return await handler.revoke_party_relationship(command)
