"""Transport DTOs for F1 contact classification/possession, relationships and
client-to-client Representations."""

from collections.abc import Mapping
from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from request_engine.modules.tenancy.contracts.party_links import (
    ContactPointRole,
    HolderRepresentationGrant,
    OwnRepresentation,
    PartyLinks,
    PartyRelationship,
    PartyRelationshipKind,
    PartyRelationshipSource,
    PartyRepresentation,
    PartyRepresentationAuthorityKind,
    PartyRepresentationGrantSource,
    PartyRepresentationScope,
    SenderParty,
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
    # Exactly one of: an explicit end, or the minor's birth date for a guardian of a
    # minor (the end is then the 18th birthday; the date itself is not stored).
    valid_until: AwareDatetime | None = None
    minor_birth_date: date | None = None
    relationship_id: UUID | None = None


class GrantRepresentationByHolderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    representative_contact: str = Field(
        min_length=3, max_length=320, examples=["whatsapp:+18095550123"]
    )
    representative_display_name: str = Field(min_length=1, max_length=120)
    scopes: list[PartyRepresentationScope] = Field(min_length=1, max_length=2)
    valid_days: int = Field(default=90, ge=1, le=90)


class RevokeRepresentationByHolderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, min_length=1, max_length=500)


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
    # Filled in the list view (parties_relationships_list); null elsewhere.
    party_display_name: str | None = None
    related_party_display_name: str | None = None

    @classmethod
    def from_contract(
        cls, item: PartyRelationship, names: Mapping[UUID, str] | None = None
    ) -> "PartyRelationshipView":
        names = names or {}
        return cls(
            party_display_name=names.get(item.party_id),
            related_party_display_name=names.get(item.related_party_id),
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
    # Filled in the list view (parties_relationships_list); null elsewhere.
    representative_display_name: str | None = None
    represented_display_name: str | None = None

    @classmethod
    def from_contract(
        cls, item: PartyRepresentation, names: Mapping[UUID, str] | None = None
    ) -> "PartyRepresentationView":
        names = names or {}
        return cls(
            representative_display_name=names.get(item.representative_party_id),
            represented_display_name=names.get(item.represented_party_id),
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
                PartyRelationshipView.from_contract(r, links.display_names)
                for r in links.relationships
            ),
            representations=tuple(
                PartyRepresentationView.from_contract(r, links.display_names)
                for r in links.representations
            ),
        )


class HolderRepresentationGrantView(BaseModel):
    representative_party_id: UUID
    representations: tuple[PartyRepresentationView, ...]

    @classmethod
    def from_contract(cls, grant: HolderRepresentationGrant) -> "HolderRepresentationGrantView":
        return cls(
            representative_party_id=grant.representative_party_id,
            representations=tuple(
                PartyRepresentationView.from_contract(r) for r in grant.representations
            ),
        )


class OwnRepresentationView(BaseModel):
    representation_id: UUID
    direction: Literal["granted", "received"]
    other_party_id: UUID
    other_display_name: str
    scope_key: str
    authority_kind: str
    grant_source: str
    valid_until: datetime
    revision: int

    @classmethod
    def from_contract(cls, item: OwnRepresentation) -> "OwnRepresentationView":
        return cls(
            representation_id=item.representation_id,
            direction="granted" if item.direction == "granted" else "received",
            other_party_id=item.other_party_id,
            other_display_name=item.other_display_name,
            scope_key=item.scope_key,
            authority_kind=item.authority_kind,
            grant_source=item.grant_source,
            valid_until=item.valid_until,
            revision=item.revision,
        )


class OwnRepresentationListView(BaseModel):
    items: tuple[OwnRepresentationView, ...]


class SenderPartyView(BaseModel):
    party_id: UUID
    relation: Literal["holder", "attestable", "listed"]
    display_name: str | None = Field(
        description="Shown for the holder and for a listed record the sender named; null "
        "for an attestable record (not proven yet)."
    )
    name_matches: bool | None = Field(
        description="Whether the record fits the `name` the sender gave (null without it)."
    )

    @classmethod
    def from_contract(cls, item: SenderParty) -> "SenderPartyView":
        relation: Literal["holder", "attestable", "listed"] = (
            "holder"
            if item.relation == "holder"
            else "attestable"
            if item.relation == "attestable"
            else "listed"
        )
        return cls(
            party_id=item.party_id,
            relation=relation,
            display_name=item.display_name,
            name_matches=item.name_matches,
        )


class SenderPartyListView(BaseModel):
    items: tuple[SenderPartyView, ...]
