"""Row and replay-receipt codecs for Party relationships and Representations."""

from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy.engine import RowMapping

from request_engine.modules.tenancy.contracts.party_links import (
    PartyRelationship,
    PartyRepresentation,
)

RELATIONSHIP_COLUMNS = (
    "id, party_id, related_party_id, kind, source, provenance_reference,"
    " recorded_by_principal_id, status, valid_from, valid_until, revoked_at,"
    " revoked_by_principal_id, revocation_reason, created_at"
)
REPRESENTATION_COLUMNS = (
    "id, representative_party_id, represented_party_id, scope_key, authority_kind,"
    " grant_source, granted_by_principal_id, provenance_reference, relationship_id, status,"
    " valid_from, valid_until, revoked_at, revoked_by_principal_id, revocation_reason,"
    " revision, created_at, updated_at"
)


def relationship_from_row(row: RowMapping) -> PartyRelationship:
    return PartyRelationship(
        relationship_id=cast(UUID, row["id"]),
        party_id=cast(UUID, row["party_id"]),
        related_party_id=cast(UUID, row["related_party_id"]),
        kind=cast(str, row["kind"]),
        source=cast(str, row["source"]),
        provenance_reference=cast(str, row["provenance_reference"]),
        recorded_by_principal_id=cast(UUID, row["recorded_by_principal_id"]),
        status=cast(str, row["status"]),
        valid_from=cast(datetime, row["valid_from"]),
        valid_until=cast(datetime | None, row["valid_until"]),
        revoked_at=cast(datetime | None, row["revoked_at"]),
        revoked_by_principal_id=cast(UUID | None, row["revoked_by_principal_id"]),
        revocation_reason=cast(str | None, row["revocation_reason"]),
        created_at=cast(datetime, row["created_at"]),
    )


def representation_from_row(row: RowMapping) -> PartyRepresentation:
    return PartyRepresentation(
        representation_id=cast(UUID, row["id"]),
        representative_party_id=cast(UUID, row["representative_party_id"]),
        represented_party_id=cast(UUID, row["represented_party_id"]),
        scope_key=cast(str, row["scope_key"]),
        authority_kind=cast(str, row["authority_kind"]),
        grant_source=cast(str, row["grant_source"]),
        granted_by_principal_id=cast(UUID, row["granted_by_principal_id"]),
        provenance_reference=cast(str, row["provenance_reference"]),
        relationship_id=cast(UUID | None, row["relationship_id"]),
        status=cast(str, row["status"]),
        valid_from=cast(datetime, row["valid_from"]),
        valid_until=cast(datetime, row["valid_until"]),
        revoked_at=cast(datetime | None, row["revoked_at"]),
        revoked_by_principal_id=cast(UUID | None, row["revoked_by_principal_id"]),
        revocation_reason=cast(str | None, row["revocation_reason"]),
        revision=cast(int, row["revision"]),
        created_at=cast(datetime, row["created_at"]),
        updated_at=cast(datetime, row["updated_at"]),
    )


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _uuid_text(value: UUID | None) -> str | None:
    return str(value) if value is not None else None


def _parse_time(value: object) -> datetime | None:
    return datetime.fromisoformat(cast(str, value)) if value is not None else None


def _parse_uuid(value: object) -> UUID | None:
    return UUID(cast(str, value)) if value is not None else None


def relationship_to_json(item: PartyRelationship) -> dict[str, object]:
    return {
        "relationship_id": str(item.relationship_id),
        "party_id": str(item.party_id),
        "related_party_id": str(item.related_party_id),
        "kind": item.kind,
        "source": item.source,
        "provenance_reference": item.provenance_reference,
        "recorded_by_principal_id": str(item.recorded_by_principal_id),
        "status": item.status,
        "valid_from": item.valid_from.isoformat(),
        "valid_until": _iso(item.valid_until),
        "revoked_at": _iso(item.revoked_at),
        "revoked_by_principal_id": _uuid_text(item.revoked_by_principal_id),
        "revocation_reason": item.revocation_reason,
        "created_at": item.created_at.isoformat(),
    }


def relationship_from_json(data: dict[str, object]) -> PartyRelationship:
    return PartyRelationship(
        relationship_id=UUID(cast(str, data["relationship_id"])),
        party_id=UUID(cast(str, data["party_id"])),
        related_party_id=UUID(cast(str, data["related_party_id"])),
        kind=cast(str, data["kind"]),
        source=cast(str, data["source"]),
        provenance_reference=cast(str, data["provenance_reference"]),
        recorded_by_principal_id=UUID(cast(str, data["recorded_by_principal_id"])),
        status=cast(str, data["status"]),
        valid_from=datetime.fromisoformat(cast(str, data["valid_from"])),
        valid_until=_parse_time(data["valid_until"]),
        revoked_at=_parse_time(data["revoked_at"]),
        revoked_by_principal_id=_parse_uuid(data["revoked_by_principal_id"]),
        revocation_reason=cast(str | None, data["revocation_reason"]),
        created_at=datetime.fromisoformat(cast(str, data["created_at"])),
    )


def representation_to_json(item: PartyRepresentation) -> dict[str, object]:
    return {
        "representation_id": str(item.representation_id),
        "representative_party_id": str(item.representative_party_id),
        "represented_party_id": str(item.represented_party_id),
        "scope_key": item.scope_key,
        "authority_kind": item.authority_kind,
        "grant_source": item.grant_source,
        "granted_by_principal_id": str(item.granted_by_principal_id),
        "provenance_reference": item.provenance_reference,
        "relationship_id": _uuid_text(item.relationship_id),
        "status": item.status,
        "valid_from": item.valid_from.isoformat(),
        "valid_until": item.valid_until.isoformat(),
        "revoked_at": _iso(item.revoked_at),
        "revoked_by_principal_id": _uuid_text(item.revoked_by_principal_id),
        "revocation_reason": item.revocation_reason,
        "revision": item.revision,
        "created_at": item.created_at.isoformat(),
        "updated_at": item.updated_at.isoformat(),
    }


def representation_from_json(data: dict[str, object]) -> PartyRepresentation:
    return PartyRepresentation(
        representation_id=UUID(cast(str, data["representation_id"])),
        representative_party_id=UUID(cast(str, data["representative_party_id"])),
        represented_party_id=UUID(cast(str, data["represented_party_id"])),
        scope_key=cast(str, data["scope_key"]),
        authority_kind=cast(str, data["authority_kind"]),
        grant_source=cast(str, data["grant_source"]),
        granted_by_principal_id=UUID(cast(str, data["granted_by_principal_id"])),
        provenance_reference=cast(str, data["provenance_reference"]),
        relationship_id=_parse_uuid(data["relationship_id"]),
        status=cast(str, data["status"]),
        valid_from=datetime.fromisoformat(cast(str, data["valid_from"])),
        valid_until=datetime.fromisoformat(cast(str, data["valid_until"])),
        revoked_at=_parse_time(data["revoked_at"]),
        revoked_by_principal_id=_parse_uuid(data["revoked_by_principal_id"]),
        revocation_reason=cast(str | None, data["revocation_reason"]),
        revision=cast(int, data["revision"]),
        created_at=datetime.fromisoformat(cast(str, data["created_at"])),
        updated_at=datetime.fromisoformat(cast(str, data["updated_at"])),
    )
