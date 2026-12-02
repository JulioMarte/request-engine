"""Party registry view assembly and idempotent-replay JSON serialization."""

from datetime import datetime
from typing import TypedDict, cast
from uuid import UUID

from sqlalchemy.engine import RowMapping

from request_engine.modules.tenancy.contracts.party_registry import (
    PartyContactPoint,
    PartyIdentityDocument,
    PartySourceKind,
    RegisteredParty,
)


def contact_point_views_from_rows(rows: list[RowMapping]) -> tuple[PartyContactPoint, ...]:
    views: list[PartyContactPoint] = []
    for row in rows:
        raw_kind = cast(str | None, row["source_kind"])
        views.append(
            PartyContactPoint(
                party_id=cast(UUID, row["party_id"]),
                contact_point_id=cast(UUID, row["id"]),
                channel=cast(str, row["channel"]),
                normalized_value=cast(str, row["normalized_value"]),
                verified=cast(bool, row["verified"]),
                source_kind=PartySourceKind(raw_kind) if raw_kind else None,
                **contact_point_authority_from_row(row),
            )
        )
    return tuple(views)


class ContactPointAuthorityFields(TypedDict):
    role: str
    belongs_to_party_id: UUID | None
    possession_verified_at: datetime | None
    listed_for_another: bool


def contact_point_authority_from_row(row: RowMapping) -> ContactPointAuthorityFields:
    """Decode the F1 classification/possession columns when the row carries them."""

    return {
        "role": cast(str, row.get("role") or "primary"),
        "belongs_to_party_id": cast(UUID | None, row.get("belongs_to_party_id")),
        "possession_verified_at": cast(datetime | None, row.get("possession_verified_at")),
        "listed_for_another": bool(row.get("listed_for_another") or False),
    }


def contact_point_authority_to_json(item: PartyContactPoint) -> dict[str, object]:
    return {
        "role": item.role,
        "belongs_to_party_id": (
            str(item.belongs_to_party_id) if item.belongs_to_party_id is not None else None
        ),
        "possession_verified_at": (
            item.possession_verified_at.isoformat()
            if item.possession_verified_at is not None
            else None
        ),
        "listed_for_another": item.listed_for_another,
    }


def contact_point_authority_from_json(item: dict[str, object]) -> ContactPointAuthorityFields:
    """Older replay receipts predate F1 and decode as primary, own, unpossessed."""

    belongs_to = cast(str | None, item.get("belongs_to_party_id"))
    possessed_at = cast(str | None, item.get("possession_verified_at"))
    return {
        "role": cast(str, item.get("role") or "primary"),
        "belongs_to_party_id": UUID(belongs_to) if belongs_to is not None else None,
        "possession_verified_at": (
            datetime.fromisoformat(possessed_at) if possessed_at is not None else None
        ),
        "listed_for_another": bool(item.get("listed_for_another") or False),
    }


def document_views_from_rows(rows: list[RowMapping]) -> tuple[PartyIdentityDocument, ...]:
    return tuple(
        PartyIdentityDocument(
            party_id=cast(UUID, row["party_id"]),
            document_id=cast(UUID, row["id"]),
            kind=cast(str, row["kind"]),
            authority=cast(str | None, row["authority"]),
            normalized_value=cast(str, row["normalized_value"]),
        )
        for row in rows
    )


def view_from_rows(
    party_row: RowMapping,
    contact_rows: list[RowMapping],
    document_rows: list[RowMapping],
) -> RegisteredParty:
    return RegisteredParty(
        party_id=cast(UUID, party_row["party_id"]),
        organization_id=cast(UUID, party_row["organization_id"]),
        party_kind=cast(str, party_row["party_kind"]),
        display_name=cast(str, party_row["display_name"]),
        active=cast(bool, party_row["active"]),
        contact_points=contact_point_views_from_rows(contact_rows),
        documents=document_views_from_rows(document_rows),
    )


def party_to_json(view: RegisteredParty) -> dict[str, object]:
    return {
        "party_id": str(view.party_id),
        "organization_id": str(view.organization_id),
        "party_kind": view.party_kind,
        "display_name": view.display_name,
        "active": view.active,
        "contact_points": [
            {
                "party_id": str(item.party_id),
                "contact_point_id": str(item.contact_point_id),
                "channel": item.channel,
                "normalized_value": item.normalized_value,
                "verified": item.verified,
                "source_kind": item.source_kind.value if item.source_kind else None,
                **contact_point_authority_to_json(item),
            }
            for item in view.contact_points
        ],
        "documents": [
            {
                "party_id": str(item.party_id),
                "document_id": str(item.document_id),
                "kind": item.kind,
                "authority": item.authority,
                "normalized_value": item.normalized_value,
            }
            for item in view.documents
        ],
    }


def party_from_json(data: dict[str, object]) -> RegisteredParty:
    return RegisteredParty(
        party_id=UUID(cast(str, data["party_id"])),
        organization_id=UUID(cast(str, data["organization_id"])),
        party_kind=cast(str, data["party_kind"]),
        display_name=cast(str, data["display_name"]),
        active=cast(bool, data["active"]),
        contact_points=tuple(
            PartyContactPoint(
                party_id=UUID(cast(str, item["party_id"])),
                contact_point_id=UUID(cast(str, item["contact_point_id"])),
                channel=cast(str, item["channel"]),
                normalized_value=cast(str, item["normalized_value"]),
                verified=cast(bool, item["verified"]),
                source_kind=(
                    PartySourceKind(cast(str, item["source_kind"]))
                    if item["source_kind"] is not None
                    else None
                ),
                **contact_point_authority_from_json(item),
            )
            for item in cast(list[dict[str, object]], data["contact_points"])
        ),
        documents=tuple(
            PartyIdentityDocument(
                party_id=UUID(cast(str, item["party_id"])),
                document_id=UUID(cast(str, item["document_id"])),
                kind=cast(str, item["kind"]),
                authority=cast(str | None, item.get("authority")),
                normalized_value=cast(str, item["normalized_value"]),
            )
            for item in cast(list[dict[str, object]], data["documents"])
        ),
    )
