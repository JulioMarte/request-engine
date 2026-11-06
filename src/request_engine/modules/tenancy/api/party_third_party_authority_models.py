"""Transport DTOs for F1 contact classification/possession, relationships and
client-to-client Representations."""

from datetime import datetime
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from request_engine.modules.tenancy.contracts.party_links import (
    ContactPointRole,
    PartyLinks,
    PartyRelationship,
    PartyRelationshipKind,
    PartyRelationshipSource,
    PartyRepresentation,
    PartyRepresentationAuthorityKind,
    PartyRepresentationGrantSource,
    PartyRepresentationScope,
)

_TEXT = Field(min_length=1, max_length=500)


class ClassifyContactPointBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: ContactPointRole
    belongs_to_party_id: UUID | None = None


class VerifyContactPossessionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provenance_reference: str = _TEXT


class WithdrawalReasonBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = _TEXT


class RecordPartyRelationshipBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    related_party_id: UUID
    kind: PartyRelationshipKind
    source: PartyRelationshipSource
    provenance_reference: str = _TEXT
    valid_until: AwareDatetime | None = None


class GrantPartyRepresentationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    representative_party_id: UUID
    scopes: list[PartyRepresentationScope] = Field(min_length=1, max_length=2)
    authority_kind: PartyRepresentationAuthorityKind
    grant_source: PartyRepresentationGrantSource
    provenance_reference: str = _TEXT
    valid_until: AwareDatetime
    relationship_id: UUID | None = None


class PartyRelationshipView(BaseModel):
    relationship_id: UUID
    party_id: UUID
    related_party_id: UUID
    kind: str
    source: str
    provenance_reference: str
    recorded_by_principal_id: UUID
    status: str
    valid_from: datetime
    valid_until: datetime | None
    revoked_at: datetime | None
    revoked_by_principal_id: UUID | None
    revocation_reason: str | None
    created_at: datetime

    @classmethod
    def from_contract(cls, item: PartyRelationship) -> "PartyRelationshipView":
        return cls(
            relationship_id=item.relationship_id,
            party_id=item.party_id,
            related_party_id=item.related_party_id,
            kind=item.kind,
            source=item.source,
            provenance_reference=item.provenance_reference,
            recorded_by_principal_id=item.recorded_by_principal_id,
            status=item.status,
            valid_from=item.valid_from,
            valid_until=item.valid_until,
            revoked_at=item.revoked_at,
            revoked_by_principal_id=item.revoked_by_principal_id,
            revocation_reason=item.revocation_reason,
            created_at=item.created_at,
        )


class PartyRepresentationView(BaseModel):
    representation_id: UUID
    representative_party_id: UUID
    represented_party_id: UUID
    scope_key: str
    authority_kind: str
    grant_source: str
    granted_by_principal_id: UUID
    provenance_reference: str
    relationship_id: UUID | None
    status: str
    valid_from: datetime
    valid_until: datetime
    revoked_at: datetime | None
    revoked_by_principal_id: UUID | None
    revocation_reason: str | None
    revision: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_contract(cls, item: PartyRepresentation) -> "PartyRepresentationView":
        return cls(
            representation_id=item.representation_id,
            representative_party_id=item.representative_party_id,
            represented_party_id=item.represented_party_id,
            scope_key=item.scope_key,
            authority_kind=item.authority_kind,
            grant_source=item.grant_source,
            granted_by_principal_id=item.granted_by_principal_id,
            provenance_reference=item.provenance_reference,
            relationship_id=item.relationship_id,
            status=item.status,
            valid_from=item.valid_from,
            valid_until=item.valid_until,
            revoked_at=item.revoked_at,
            revoked_by_principal_id=item.revoked_by_principal_id,
            revocation_reason=item.revocation_reason,
            revision=item.revision,
            created_at=item.created_at,
            updated_at=item.updated_at,
        )


class PartyRepresentationGrantView(BaseModel):
    representations: tuple[PartyRepresentationView, ...]


class PartyLinksView(BaseModel):
    party_id: UUID
    relationships: tuple[PartyRelationshipView, ...]
    representations: tuple[PartyRepresentationView, ...]

    @classmethod
    def from_contract(cls, links: PartyLinks) -> "PartyLinksView":
        return cls(
            party_id=links.party_id,
            relationships=tuple(
                PartyRelationshipView.from_contract(r) for r in links.relationships
            ),
            representations=tuple(
                PartyRepresentationView.from_contract(r) for r in links.representations
            ),
        )
