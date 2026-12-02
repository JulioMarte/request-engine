"""Published Party relationship and client-to-client Representation surfaces (F1).

A `PartyRelationship` is informative only: it never grants authority. A
`PartyRepresentation` lets a representative Party act for a represented Party
with one exact scope until it expires or is revoked. Both are staff-recorded.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from uuid import UUID


class ContactPointRole(StrEnum):
    PRIMARY = "primary"
    ALTERNATE = "alternate"


class PartyRelationshipKind(StrEnum):
    """`related_party_id` IS `<kind>` OF `party_id`."""

    PARTNER = "partner"
    GUARDIAN = "guardian"
    CHILD = "child"
    CAREGIVER = "caregiver"
    EMERGENCY_CONTACT = "emergency_contact"


class PartyRelationshipSource(StrEnum):
    HOLDER_DECLARED = "holder_declared"
    STAFF_VERIFIED_DOCUMENT = "staff_verified_document"


class PartyRepresentationScope(StrEnum):
    APPOINTMENTS_BOOK = "appointments.book"
    APPOINTMENTS_MANAGE = "appointments.manage"


class PartyRepresentationAuthorityKind(StrEnum):
    GUARDIAN = "guardian"
    AUTHORIZED_CONTACT = "authorized_contact"


class PartyRepresentationGrantSource(StrEnum):
    STAFF_VERIFIED_DOCUMENT = "staff_verified_document"
    HOLDER_IN_PERSON = "holder_in_person"
    # Granted by the holder from their own verified number (never by staff input).
    HOLDER_CHANNEL = "holder_channel"


class PartyLinkStatus(StrEnum):
    ACTIVE = "active"
    REVOKED = "revoked"


@dataclass(frozen=True, slots=True)
class PartyRelationship:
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


@dataclass(frozen=True, slots=True)
class PartyRepresentation:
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


@dataclass(frozen=True, slots=True)
class PartyLinks:
    """Every relationship and Representation touching one Party, both directions."""

    party_id: UUID
    relationships: tuple[PartyRelationship, ...]
    representations: tuple[PartyRepresentation, ...]
    # Display names of every Party named above (tenant-scoped), so staff see who.
    display_names: Mapping[UUID, str] = field(default_factory=dict[UUID, str])


@dataclass(frozen=True, slots=True)
class HolderRepresentationGrant:
    """What a holder's own authorization created (one Representation per scope)."""

    representative_party_id: UUID
    representative_created: bool
    representations: tuple[PartyRepresentation, ...]


@dataclass(frozen=True, slots=True)
class SenderParty:
    """A Party the attested sender may act as or book for (``parties_list_mine``).

    ``holder``: the current possessor of the sender's own number (name shown);
    ``attestable``: the single record the next attested command would make the possessor
    (name withheld until then: a number reception mistyped must not reveal a stranger);
    ``listed``: another record listing the number, returned only when its name fits the
    name the sender gave (book only).
    """

    party_id: UUID
    relation: str
    display_name: str | None
    name_matches: bool | None


@dataclass(frozen=True, slots=True)
class OwnRepresentation:
    """A current Representation seen from the attested sender's own Party.

    ``granted``: the sender is represented (people the sender authorized, or a guardian
    the clinic registered); ``received``: the sender represents ``other_party_id``.
    """

    representation_id: UUID
    direction: str
    other_party_id: UUID
    other_display_name: str
    scope_key: str
    authority_kind: str
    grant_source: str
    valid_until: datetime
    revision: int
