"""PostgreSQL `parties.read_relationships` reader (both directions, all statuses)."""

from sqlalchemy import text

from request_engine.modules.tenancy.adapters.db.party_link_codec import (
    RELATIONSHIP_COLUMNS,
    REPRESENTATION_COLUMNS,
    relationship_from_row,
    representation_from_row,
)
from request_engine.modules.tenancy.application.errors import PartyNotFound
from request_engine.modules.tenancy.application.queries.party_links import PartyLinksQuery
from request_engine.modules.tenancy.contracts.party_links import PartyLinks
from request_engine.platform.db.session import SessionFactory, tenant_transaction

_PARTY_EXISTS_SQL = text(
    "SELECT 1 FROM request_engine.parties WHERE organization_id = :organization_id"
    " AND id = :party_id"
)
_RELATIONSHIPS_SQL = text(
    f"SELECT {RELATIONSHIP_COLUMNS} FROM request_engine.party_relationships"
    " WHERE organization_id = :organization_id"
    " AND (party_id = :party_id OR related_party_id = :party_id)"
    " ORDER BY created_at, id"
)
_REPRESENTATIONS_SQL = text(
    f"SELECT {REPRESENTATION_COLUMNS} FROM request_engine.party_representations"
    " WHERE organization_id = :organization_id"
    " AND (represented_party_id = :party_id OR representative_party_id = :party_id)"
    " ORDER BY created_at, id"
)


class PostgresPartyLinkReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def read_party_links(self, query: PartyLinksQuery) -> PartyLinks:
        params = {"organization_id": query.organization_id, "party_id": query.party_id}
        async with tenant_transaction(self._session_factory, query.organization_id) as session:
            if (await session.execute(_PARTY_EXISTS_SQL, params)).first() is None:
                raise PartyNotFound(query.party_id)
            relationships = (await session.execute(_RELATIONSHIPS_SQL, params)).mappings().all()
            representations = (await session.execute(_REPRESENTATIONS_SQL, params)).mappings().all()
        return PartyLinks(
            party_id=query.party_id,
            relationships=tuple(relationship_from_row(row) for row in relationships),
            representations=tuple(representation_from_row(row) for row in representations),
        )
