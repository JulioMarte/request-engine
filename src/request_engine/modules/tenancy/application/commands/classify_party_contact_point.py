"""`parties.classify_contact_point` application command (F1 third-party identity).

Sets a contact point's role (`primary`/`alternate`) and whether the value on
this Party's record belongs to another Party (for example the mother's phone
on a child's record). Classification never grants authority by itself.
"""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.tenancy.application.errors import PartyAuthorityInputInvalid
from request_engine.modules.tenancy.contracts.party_links import ContactPointRole
from request_engine.modules.tenancy.contracts.party_registry import PartyContactPoint


@dataclass(frozen=True, slots=True)
class ClassifyPartyContactPointCommand:
    organization_id: UUID
    principal_id: UUID
    party_id: UUID
    contact_point_id: UUID
    role: ContactPointRole
    belongs_to_party_id: UUID | None
    idempotency_key: str


class ClassifyPartyContactPointHandler(Protocol):
    async def classify_party_contact_point(
        self, command: ClassifyPartyContactPointCommand
    ) -> PartyContactPoint: ...


async def classify_party_contact_point(
    handler: ClassifyPartyContactPointHandler,
    command: ClassifyPartyContactPointCommand,
) -> PartyContactPoint:
    if not command.idempotency_key:
        raise PartyAuthorityInputInvalid("idempotency_key is required")
    if command.belongs_to_party_id == command.party_id:
        raise PartyAuthorityInputInvalid(
            "belongs_to_party_id must name another Party, not the contact point's own Party"
        )
    return await handler.classify_party_contact_point(command)
