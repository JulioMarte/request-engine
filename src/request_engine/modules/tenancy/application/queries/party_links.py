"""`parties.read_relationships` application query (F1 third-party identity)."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.tenancy.contracts.party_links import PartyLinks, SenderParty
from request_engine.platform.security.inbound_contact import InboundContact


@dataclass(frozen=True, slots=True)
class PartyLinksQuery:
    organization_id: UUID
    party_id: UUID


class PartyLinksReader(Protocol):
    async def read_party_links(self, query: PartyLinksQuery) -> PartyLinks: ...


class SenderPartiesReader(Protocol):
    async def list_sender_parties(
        self, organization_id: UUID, sender: InboundContact, name: str | None
    ) -> tuple[SenderParty, ...]: ...


async def read_party_links(reader: PartyLinksReader, query: PartyLinksQuery) -> PartyLinks:
    return await reader.read_party_links(query)
