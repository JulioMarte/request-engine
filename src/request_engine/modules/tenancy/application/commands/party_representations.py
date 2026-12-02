"""`parties.manage_representations` application commands (F1 third-party identity).

A client-to-client Representation lets a representative Party act for the
represented holder with exact scopes only, always expires (no later than 19
years after it starts) and is recorded by staff. One row is stored per scope.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Protocol
from uuid import UUID

from request_engine.modules.tenancy.application.commands.party_contact_possession import (
    require_bounded_text,
)
from request_engine.modules.tenancy.application.commands.register_party import (
    RegisterPartyCommand,
    RegisterPartyHandler,
    register_party,
)
from request_engine.modules.tenancy.application.errors import PartyAuthorityInputInvalid
from request_engine.modules.tenancy.contracts.party_links import (
    HolderRepresentationGrant,
    OwnRepresentation,
    PartyRepresentation,
    PartyRepresentationAuthorityKind,
    PartyRepresentationGrantSource,
    PartyRepresentationScope,
)
from request_engine.platform.security.inbound_contact import InboundContact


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
    if command.grant_source is PartyRepresentationGrantSource.HOLDER_CHANNEL:
        # Only the holder's own number grants that (grant_representation_by_holder).
        raise PartyAuthorityInputInvalid("holder_channel is granted by the holder, not by staff")
    require_bounded_text(command.provenance_reference, "provenance_reference")
    return await handler.grant_party_representation(command)


async def revoke_party_representation(
    handler: PartyRepresentationHandler, command: RevokePartyRepresentationCommand
) -> PartyRepresentation:
    if not command.idempotency_key:
        raise PartyAuthorityInputInvalid("idempotency_key is required")
    require_bounded_text(command.reason, "reason")
    return await handler.revoke_party_representation(command)


# --- Guardian of a minor (staff, document witnessed; owner decision 2026-11-10) ---------

MAJORITY_AGE_YEARS = 18


def guardian_valid_until(minor_birth_date: date, *, today: date) -> datetime:
    """A guardianship of a minor ends by itself on the 18th birthday (00:00 UTC).

    Feb 29 births end on Feb 28 of a non-leap year (the earlier day: authority over an
    adult never outlives the minority). The birth date is not stored on the Party.
    """

    if minor_birth_date > today:
        raise PartyAuthorityInputInvalid("minor_birth_date cannot be in the future")
    year = minor_birth_date.year + MAJORITY_AGE_YEARS
    try:
        birthday = minor_birth_date.replace(year=year)
    except ValueError:
        birthday = date(year, 2, 28)
    if birthday <= today:
        raise PartyAuthorityInputInvalid("the person is not a minor: they are 18 or older")
    return datetime(birthday.year, birthday.month, birthday.day, tzinfo=UTC)


def require_guardian_of_minor_shape(
    authority_kind: PartyRepresentationAuthorityKind,
    grant_source: PartyRepresentationGrantSource,
) -> None:
    if authority_kind is not PartyRepresentationAuthorityKind.GUARDIAN:
        raise PartyAuthorityInputInvalid("minor_birth_date is only for a guardian of a minor")
    if grant_source is not PartyRepresentationGrantSource.STAFF_VERIFIED_DOCUMENT:
        raise PartyAuthorityInputInvalid(
            "a guardian of a minor needs grant_source staff_verified_document "
            "(birth certificate and the guardian's ID, or the court order)"
        )


# --- Holder-granted authorization from the holder's own number (owner 2026-11-10) -----

MAX_HOLDER_GRANT_DAYS = 90


@dataclass(frozen=True, slots=True)
class GrantRepresentationByHolderCommand:
    organization_id: UUID
    principal_id: UUID
    holder_contact: InboundContact
    representative_contact: InboundContact
    representative_display_name: str
    scopes: tuple[PartyRepresentationScope, ...]
    valid_days: int
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class RevokeRepresentationByHolderCommand:
    organization_id: UUID
    principal_id: UUID
    holder_contact: InboundContact
    representation_id: UUID
    reason: str | None
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class HolderGrantResolution:
    """The proven holder and, when one exists, the Party the number already names."""

    holder_party_id: UUID
    representative_party_id: UUID | None


class HolderRepresentationHandler(Protocol):
    async def resolve_holder_grant(
        self, command: GrantRepresentationByHolderCommand
    ) -> HolderGrantResolution: ...

    async def grant_by_holder(
        self,
        command: GrantRepresentationByHolderCommand,
        *,
        representative_party_id: UUID,
        representative_created: bool,
    ) -> HolderRepresentationGrant: ...

    async def revoke_by_holder(
        self, command: RevokeRepresentationByHolderCommand
    ) -> PartyRepresentation: ...

    async def list_own(
        self, organization_id: UUID, sender: InboundContact
    ) -> tuple[OwnRepresentation, ...]: ...


async def grant_representation_by_holder(
    handler: HolderRepresentationHandler,
    register_handler: RegisterPartyHandler,
    command: GrantRepresentationByHolderCommand,
    registration: RegisterPartyCommand,
) -> HolderRepresentationGrant:
    """Holder (attested, own number) -> representative Party -> one row per scope.

    The representative is the current possessor of the named number, else the single
    active Party listing it as its own, else a new person registered with that number
    (``registration``, replay-safe under its own derived idempotency key). The grant
    itself is one idempotent tenant transaction that re-proves the holder.
    """

    if not command.idempotency_key:
        raise PartyAuthorityInputInvalid("idempotency_key is required")
    if not 1 <= len(command.scopes) <= len(PartyRepresentationScope):
        raise PartyAuthorityInputInvalid("scopes must name one or two appointment scopes")
    if len(set(command.scopes)) != len(command.scopes):
        raise PartyAuthorityInputInvalid("scopes must be unique")
    if not 1 <= command.valid_days <= MAX_HOLDER_GRANT_DAYS:
        raise PartyAuthorityInputInvalid(
            f"valid_days must be between 1 and {MAX_HOLDER_GRANT_DAYS}"
        )
    if command.representative_contact == command.holder_contact:
        raise PartyAuthorityInputInvalid("a holder cannot authorize their own number")
    name = command.representative_display_name.strip()
    if not 1 <= len(name) <= 120:
        raise PartyAuthorityInputInvalid("representative_display_name must have 1..120 chars")
    resolution = await handler.resolve_holder_grant(command)
    representative_party_id = resolution.representative_party_id
    created = False
    if representative_party_id is None:
        party = await register_party(register_handler, registration)
        representative_party_id, created = party.party_id, True
    return await handler.grant_by_holder(
        command, representative_party_id=representative_party_id, representative_created=created
    )


async def revoke_representation_by_holder(
    handler: HolderRepresentationHandler, command: RevokeRepresentationByHolderCommand
) -> PartyRepresentation:
    if not command.idempotency_key:
        raise PartyAuthorityInputInvalid("idempotency_key is required")
    if command.reason is not None:
        require_bounded_text(command.reason, "reason")
    return await handler.revoke_by_holder(command)


def resolve_grant_valid_until(
    *,
    valid_until: datetime | None,
    minor_birth_date: date | None,
    authority_kind: PartyRepresentationAuthorityKind,
    grant_source: PartyRepresentationGrantSource,
    today: date,
) -> datetime:
    """Exactly one of an explicit end or a minor's birth date (guardian until 18)."""

    if minor_birth_date is None:
        if valid_until is None:
            raise PartyAuthorityInputInvalid("valid_until or minor_birth_date is required")
        return valid_until
    if valid_until is not None:
        raise PartyAuthorityInputInvalid("give valid_until or minor_birth_date, not both")
    require_guardian_of_minor_shape(authority_kind, grant_source)
    return guardian_valid_until(minor_birth_date, today=today)
