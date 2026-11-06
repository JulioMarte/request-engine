"""`parties.read_relationships` application query (F1 third-party identity)."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.tenancy.contracts.party_links import PartyLinks


@dataclass(frozen=True, slots=True)
class PartyLinksQuery:
    organization_id: UUID
    party_id: UUID


class PartyLinksReader(Protocol):
    async def read_party_links(self, query: PartyLinksQuery) -> PartyLinks: ...


async def read_party_links(reader: PartyLinksReader, query: PartyLinksQuery) -> PartyLinks:
    return await reader.read_party_links(query)
