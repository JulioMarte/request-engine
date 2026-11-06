"""PostgreSQL Party relationship and client-to-client Representation commands (F1).

READ/LOCK: both Parties `FOR SHARE` in id order (opaque 404 when missing or
inactive); revocations lock the link row `FOR UPDATE`. VALIDATE: future /
bounded validity is evaluated against `clock_timestamp()` in the same
transaction that inserts. WRITE: inserts rely on the partial unique "one active
link" indexes (23505 -> typed 409) and the guard trigger that allows only the
active -> revoked transition. Revoking an already revoked row is a no-op.
"""

from collections.abc import Iterable
from typing import cast
from uuid import UUID

from sqlalchemy import Executable, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.tenancy.adapters.db.party_link_codec import (
    RELATIONSHIP_COLUMNS,
    REPRESENTATION_COLUMNS,
    relationship_from_json,
    relationship_from_row,
    relationship_to_json,
    representation_from_json,
    representation_from_row,
    representation_to_json,
)
from request_engine.modules.tenancy.adapters.db.party_link_support import (
    audit_link,
    lock_parties,
    run_authority_command,
)
from request_engine.modules.tenancy.adapters.db.party_registry_conflicts import unique_violation
from request_engine.modules.tenancy.application.commands.party_relationships import (
    RecordPartyRelationshipCommand,
    RevokePartyRelationshipCommand,
)
from request_engine.modules.tenancy.application.commands.party_representations import (
    GrantPartyRepresentationCommand,
    RevokePartyRepresentationCommand,
)
from request_engine.modules.tenancy.application.errors import (
    PartyAuthorityInputInvalid,
    PartyRelationshipExists,
    PartyRelationshipNotFound,
    PartyRepresentationExists,
    PartyRepresentationNotFound,
)
from request_engine.modules.tenancy.contracts.party_links import (
    PartyRelationship,
    PartyRepresentation,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.idempotency.postgres import command_fingerprint, complete_idempotency

_RELATIONSHIP_CAPABILITY = "parties.manage_relationships"
_REPRESENTATION_CAPABILITY = "parties.manage_representations"
_RELATIONSHIP_UNIQUE = "party_relationships_active_link_uq"
_REPRESENTATION_UNIQUE = "party_representations_active_scope_uq"

_VALIDITY_SQL = text(
    "SELECT CAST(:valid_until AS timestamptz) > clock_timestamp() AS future,"
    " CAST(:valid_until AS timestamptz) <= clock_timestamp() + interval '19 years' AS bounded"
)
_INSERT_RELATIONSHIP_SQL = text(
    "INSERT INTO request_engine.party_relationships"
    " (organization_id, party_id, related_party_id, kind, source, provenance_reference,"
    "  recorded_by_principal_id, valid_until)"
    " VALUES (:organization_id, :party_id, :related_party_id, :kind, :source, :provenance,"
    "  :principal_id, :valid_until)"
    f" RETURNING {RELATIONSHIP_COLUMNS}"
)
_LOCK_RELATIONSHIP_SQL = text(
    f"SELECT {RELATIONSHIP_COLUMNS} FROM request_engine.party_relationships"
    " WHERE organization_id = :organization_id AND id = :relationship_id"
    " AND party_id = :party_id FOR UPDATE"
)
_REVOKE_RELATIONSHIP_SQL = text(
    "UPDATE request_engine.party_relationships"
    " SET status = 'revoked', revoked_at = clock_timestamp(),"
    " revoked_by_principal_id = :principal_id, revocation_reason = :reason"
    " WHERE organization_id = :organization_id AND id = :relationship_id"
    f" RETURNING {RELATIONSHIP_COLUMNS}"
)
_LINKING_RELATIONSHIP_SQL = text(
    "SELECT id FROM request_engine.party_relationships"
    " WHERE organization_id = :organization_id AND id = :relationship_id"
    " AND status = 'active' AND (valid_until IS NULL OR valid_until > clock_timestamp())"
    " AND ((party_id = :a AND related_party_id = :b)"
    "   OR (party_id = :b AND related_party_id = :a))"
    " FOR SHARE"
)
_INSERT_REPRESENTATION_SQL = text(
    "INSERT INTO request_engine.party_representations"
    " (organization_id, representative_party_id, represented_party_id, scope_key,"
    "  authority_kind, grant_source, granted_by_principal_id, provenance_reference,"
    "  relationship_id, valid_until)"
    " VALUES (:organization_id, :representative_party_id, :represented_party_id, :scope_key,"
    "  :authority_kind, :grant_source, :principal_id, :provenance, :relationship_id,"
    "  :valid_until)"
    f" RETURNING {REPRESENTATION_COLUMNS}"
)
_LOCK_REPRESENTATION_SQL = text(
    f"SELECT {REPRESENTATION_COLUMNS} FROM request_engine.party_representations"
    " WHERE organization_id = :organization_id AND id = :representation_id"
    " AND represented_party_id = :party_id FOR UPDATE"
)
_REVOKE_REPRESENTATION_SQL = text(
    "UPDATE request_engine.party_representations"
    " SET status = 'revoked', revoked_at = clock_timestamp(),"
    " revoked_by_principal_id = :principal_id, revocation_reason = :reason"
    " WHERE organization_id = :organization_id AND id = :representation_id"
    f" RETURNING {REPRESENTATION_COLUMNS}"
)


async def _one(
    session: AsyncSession, statement: Executable, params: dict[str, object]
) -> RowMapping:
    return (await session.execute(statement, params)).mappings().one()


async def _first(
    session: AsyncSession, statement: Executable, params: dict[str, object]
) -> RowMapping | None:
    return (await session.execute(statement, params)).mappings().first()


async def _require_valid_until(
    session: AsyncSession, valid_until: object, *, bounded: bool
) -> None:
    row = await _one(session, _VALIDITY_SQL, {"valid_until": valid_until})
    if not row["future"]:
        raise PartyAuthorityInputInvalid("valid_until must be in the future")
    if bounded and not row["bounded"]:
        raise PartyAuthorityInputInvalid("valid_until must be at most 19 years from now")


def _relationships_receipt(item: PartyRelationship) -> dict[str, object]:
    return {"relationship": relationship_to_json(item)}


def _representations_receipt(items: Iterable[PartyRepresentation]) -> dict[str, object]:
    return {"representations": [representation_to_json(item) for item in items]}


def _replay_relationship(data: dict[str, object]) -> PartyRelationship:
    return relationship_from_json(cast(dict[str, object], data["relationship"]))


def _replay_representations(data: dict[str, object]) -> tuple[PartyRepresentation, ...]:
    return tuple(
        representation_from_json(item)
        for item in cast(list[dict[str, object]], data["representations"])
    )


class PostgresPartyLinkCommands:
    """Staff-recorded relationships and client-to-client Representations with replay."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def record_party_relationship(
        self, command: RecordPartyRelationshipCommand
    ) -> PartyRelationship:
        provenance = command.provenance_reference.strip()
        fingerprint = command_fingerprint(
            _RELATIONSHIP_CAPABILITY,
            {
                "operation": "record",
                "party_id": command.party_id,
                "related_party_id": command.related_party_id,
                "kind": command.kind.value,
                "source": command.source.value,
                "provenance_reference": provenance,
                "valid_until": command.valid_until.isoformat() if command.valid_until else None,
            },
        )

        async def mutate(session: AsyncSession, idempotency_id: UUID) -> PartyRelationship:
            await lock_parties(
                session, command.organization_id, (command.party_id, command.related_party_id)
            )
            if command.valid_until is not None:
                await _require_valid_until(session, command.valid_until, bounded=False)
            try:
                row = await _one(
                    session,
                    _INSERT_RELATIONSHIP_SQL,
                    {
                        "organization_id": command.organization_id,
                        "party_id": command.party_id,
                        "related_party_id": command.related_party_id,
                        "kind": command.kind.value,
                        "source": command.source.value,
                        "provenance": provenance,
                        "principal_id": command.principal_id,
                        "valid_until": command.valid_until,
                    },
                )
            except IntegrityError as exc:
                if unique_violation(exc, _RELATIONSHIP_UNIQUE):
                    raise PartyRelationshipExists(
                        command.party_id, command.related_party_id, command.kind.value
                    ) from None
                raise
            created = relationship_from_row(row)
            await audit_link(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability=_RELATIONSHIP_CAPABILITY,
                aggregate_kind="PartyRelationship",
                aggregate_id=created.relationship_id,
                idempotency_id=idempotency_id,
                details={
                    "operation": "record",
                    "party_id": command.party_id,
                    "related_party_id": command.related_party_id,
                    "kind": created.kind,
                    "source": created.source,
                    "provenance_reference": provenance,
                    "valid_until": created.valid_until,
                },
            )
            await complete_idempotency(session, idempotency_id, _relationships_receipt(created))
            return created

        return await run_authority_command(
            self._session_factory,
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            capability=_RELATIONSHIP_CAPABILITY,
            idempotency_key=command.idempotency_key,
            fingerprint=fingerprint,
            replay=_replay_relationship,
            mutate=mutate,
        )

    async def revoke_party_relationship(
        self, command: RevokePartyRelationshipCommand
    ) -> PartyRelationship:
        reason = command.reason.strip()
        fingerprint = command_fingerprint(
            _RELATIONSHIP_CAPABILITY,
            {
                "operation": "revoke",
                "party_id": command.party_id,
                "relationship_id": command.relationship_id,
                "reason": reason,
            },
        )

        async def mutate(session: AsyncSession, idempotency_id: UUID) -> PartyRelationship:
            current = await _first(
                session,
                _LOCK_RELATIONSHIP_SQL,
                {
                    "organization_id": command.organization_id,
                    "relationship_id": command.relationship_id,
                    "party_id": command.party_id,
                },
            )
            if current is None:
                raise PartyRelationshipNotFound(command.party_id, command.relationship_id)
            result = relationship_from_row(current)
            if result.status == "active":
                result = relationship_from_row(
                    await _one(
                        session,
                        _REVOKE_RELATIONSHIP_SQL,
                        {
                            "organization_id": command.organization_id,
                            "relationship_id": command.relationship_id,
                            "principal_id": command.principal_id,
                            "reason": reason,
                        },
                    )
                )
                await audit_link(
                    session,
                    organization_id=command.organization_id,
                    principal_id=command.principal_id,
                    capability=_RELATIONSHIP_CAPABILITY,
                    aggregate_kind="PartyRelationship",
                    aggregate_id=result.relationship_id,
                    idempotency_id=idempotency_id,
                    details={
                        "operation": "revoke",
                        "party_id": result.party_id,
                        "related_party_id": result.related_party_id,
                        "kind": result.kind,
                        "reason": reason,
                    },
                )
            await complete_idempotency(session, idempotency_id, _relationships_receipt(result))
            return result

        return await run_authority_command(
            self._session_factory,
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            capability=_RELATIONSHIP_CAPABILITY,
            idempotency_key=command.idempotency_key,
            fingerprint=fingerprint,
            replay=_replay_relationship,
            mutate=mutate,
        )

    async def grant_party_representation(
        self, command: GrantPartyRepresentationCommand
    ) -> tuple[PartyRepresentation, ...]:
        provenance = command.provenance_reference.strip()
        scopes = tuple(sorted(scope.value for scope in command.scopes))
        fingerprint = command_fingerprint(
            _REPRESENTATION_CAPABILITY,
            {
                "operation": "grant",
                "represented_party_id": command.represented_party_id,
                "representative_party_id": command.representative_party_id,
                "scopes": list(scopes),
                "authority_kind": command.authority_kind.value,
                "grant_source": command.grant_source.value,
                "provenance_reference": provenance,
                "valid_until": command.valid_until.isoformat(),
                "relationship_id": command.relationship_id,
            },
        )

        async def mutate(
            session: AsyncSession, idempotency_id: UUID
        ) -> tuple[PartyRepresentation, ...]:
            await lock_parties(
                session,
                command.organization_id,
                (command.represented_party_id, command.representative_party_id),
            )
            await _require_valid_until(session, command.valid_until, bounded=True)
            if command.relationship_id is not None:
                linking = await _first(
                    session,
                    _LINKING_RELATIONSHIP_SQL,
                    {
                        "organization_id": command.organization_id,
                        "relationship_id": command.relationship_id,
                        "a": command.represented_party_id,
                        "b": command.representative_party_id,
                    },
                )
                if linking is None:
                    raise PartyAuthorityInputInvalid(
                        "relationship_id must name an active relationship between both Parties"
                    )
            created: list[PartyRepresentation] = []
            try:
                for scope in scopes:
                    row = await _one(
                        session,
                        _INSERT_REPRESENTATION_SQL,
                        {
                            "organization_id": command.organization_id,
                            "representative_party_id": command.representative_party_id,
                            "represented_party_id": command.represented_party_id,
                            "scope_key": scope,
                            "authority_kind": command.authority_kind.value,
                            "grant_source": command.grant_source.value,
                            "principal_id": command.principal_id,
                            "provenance": provenance,
                            "relationship_id": command.relationship_id,
                            "valid_until": command.valid_until,
                        },
                    )
                    created.append(representation_from_row(row))
            except IntegrityError as exc:
                if unique_violation(exc, _REPRESENTATION_UNIQUE):
                    raise PartyRepresentationExists(
                        command.represented_party_id, command.representative_party_id
                    ) from None
                raise
            for item in created:
                await audit_link(
                    session,
                    organization_id=command.organization_id,
                    principal_id=command.principal_id,
                    capability=_REPRESENTATION_CAPABILITY,
                    aggregate_kind="PartyRepresentation",
                    aggregate_id=item.representation_id,
                    idempotency_id=idempotency_id,
                    details={
                        "operation": "grant",
                        "represented_party_id": item.represented_party_id,
                        "representative_party_id": item.representative_party_id,
                        "scope_key": item.scope_key,
                        "authority_kind": item.authority_kind,
                        "grant_source": item.grant_source,
                        "provenance_reference": provenance,
                        "relationship_id": item.relationship_id,
                        "valid_from": item.valid_from,
                        "valid_until": item.valid_until,
                    },
                )
            await complete_idempotency(session, idempotency_id, _representations_receipt(created))
            return tuple(created)

        return await run_authority_command(
            self._session_factory,
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            capability=_REPRESENTATION_CAPABILITY,
            idempotency_key=command.idempotency_key,
            fingerprint=fingerprint,
            replay=_replay_representations,
            mutate=mutate,
        )

    async def revoke_party_representation(
        self, command: RevokePartyRepresentationCommand
    ) -> PartyRepresentation:
        reason = command.reason.strip()
        fingerprint = command_fingerprint(
            _REPRESENTATION_CAPABILITY,
            {
                "operation": "revoke",
                "represented_party_id": command.represented_party_id,
                "representation_id": command.representation_id,
                "reason": reason,
            },
        )

        async def mutate(session: AsyncSession, idempotency_id: UUID) -> PartyRepresentation:
            current = await _first(
                session,
                _LOCK_REPRESENTATION_SQL,
                {
                    "organization_id": command.organization_id,
                    "representation_id": command.representation_id,
                    "party_id": command.represented_party_id,
                },
            )
            if current is None:
                raise PartyRepresentationNotFound(
                    command.represented_party_id, command.representation_id
                )
            result = representation_from_row(current)
            if result.status == "active":
                result = representation_from_row(
                    await _one(
                        session,
                        _REVOKE_REPRESENTATION_SQL,
                        {
                            "organization_id": command.organization_id,
                            "representation_id": command.representation_id,
                            "principal_id": command.principal_id,
                            "reason": reason,
                        },
                    )
                )
                await audit_link(
                    session,
                    organization_id=command.organization_id,
                    principal_id=command.principal_id,
                    capability=_REPRESENTATION_CAPABILITY,
                    aggregate_kind="PartyRepresentation",
                    aggregate_id=result.representation_id,
                    idempotency_id=idempotency_id,
                    details={
                        "operation": "revoke",
                        "represented_party_id": result.represented_party_id,
                        "representative_party_id": result.representative_party_id,
                        "scope_key": result.scope_key,
                        "reason": reason,
                    },
                )
            await complete_idempotency(
                session, idempotency_id, {"representation": representation_to_json(result)}
            )
            return result

        return await run_authority_command(
            self._session_factory,
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            capability=_REPRESENTATION_CAPABILITY,
            idempotency_key=command.idempotency_key,
            fingerprint=fingerprint,
            replay=lambda data: representation_from_json(
                cast(dict[str, object], data["representation"])
            ),
            mutate=mutate,
        )
