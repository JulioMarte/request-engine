"""PostgreSQL holder-granted client-to-client Representations (owner decision 2026-11-10).

The holder, attested from their own verified number (``X-RE-Inbound-Contact`` through a
trusted channel adapter, the WhatsApp assistant after the holder's explicit «sí»),
authorizes another person to book or manage the holder's appointments for at most 90
days, and revokes it from the same number.

Resolve (own transaction): attest the holder's number (E5, the same rule appointment
commands apply), find its current possessor and the representative Party the named
number already identifies. Grant (one idempotent tenant transaction): LOCK the holder's
possessing contact point and both Parties ``FOR SHARE`` (Party deactivation and
possession withdrawal take ``FOR UPDATE`` on those rows), VALIDATE, WRITE one
``holder_channel`` row per scope (DB CHECK: authorized_contact, at most 90 days; the
partial unique index turns a duplicate active scope into 409), EMIT audit. Revoke: LOCK
the holder's contact point and the Representation row ``FOR UPDATE``; only the represented
holder's own ``authorized_contact`` rows (a clinic-registered guardian is staff-revoked).
"""

from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.tenancy.adapters.db.party_link_codec import (
    REPRESENTATION_COLUMNS,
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
from request_engine.modules.tenancy.application.commands.party_representations import (
    GrantRepresentationByHolderCommand,
    HolderGrantResolution,
    RevokeRepresentationByHolderCommand,
)
from request_engine.modules.tenancy.application.errors import (
    HolderContactRequired,
    PartyAuthorityInputInvalid,
    PartyRepresentationExists,
    PartyRepresentationNotFound,
)
from request_engine.modules.tenancy.contracts.party_links import (
    HolderRepresentationGrant,
    OwnRepresentation,
    PartyRepresentation,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import command_fingerprint, complete_idempotency
from request_engine.platform.security.inbound_contact import InboundContact

_CAPABILITY = "parties.authorize_representative"
_UNIQUE = "party_representations_active_scope_uq"
_DEFAULT_REVOCATION = "revoked by the holder from their own number"

# The current possessor of a number as its own (possession current, active, own Party).
_POSSESSOR_SQL = """
    SELECT cp.id AS contact_point_id, cp.party_id
    FROM request_engine.party_contact_points cp
    JOIN request_engine.parties p
      ON p.organization_id = cp.organization_id AND p.id = cp.party_id
    WHERE cp.organization_id = :organization_id
      AND cp.channel = :channel
      AND cp.normalized_value = :value
      AND cp.possession_verified_at IS NOT NULL
      AND request_engine.contact_possession_is_current(
              cp.possession_method, cp.possession_last_attested_at)
      AND cp.active
      AND cp.belongs_to_party_id IS NULL
      AND p.active
"""
_LISTERS_SQL = text(
    """
    SELECT DISTINCT cp.party_id
    FROM request_engine.party_contact_points cp
    JOIN request_engine.parties p
      ON p.organization_id = cp.organization_id AND p.id = cp.party_id
    WHERE cp.organization_id = :organization_id
      AND cp.channel = :channel
      AND cp.normalized_value = :value
      AND cp.active
      AND cp.belongs_to_party_id IS NULL
      AND p.active
    LIMIT 2
    """
)
_ATTEST_SQL = text(
    "SELECT request_engine.attest_inbound_contact_possession("
    ":organization_id, :channel, :value, :principal_id)"
)
# One instant for both bounds: two clock_timestamp() calls made the 90-day CHECK
# (valid_until <= valid_from + 90 days) fail by microseconds (review 2026-11-10, finding 5).
_INSERT_SQL = text(
    "INSERT INTO request_engine.party_representations"
    " (organization_id, representative_party_id, represented_party_id, scope_key,"
    "  authority_kind, grant_source, granted_by_principal_id, provenance_reference,"
    "  valid_from, valid_until, representative_given_name)"
    " SELECT :organization_id, :representative_party_id, :represented_party_id, :scope_key,"
    "  'authorized_contact', 'holder_channel', :principal_id, :provenance,"
    "  now_.t, now_.t + make_interval(days => :valid_days), :given_name"
    " FROM (SELECT clock_timestamp() AS t) now_"
    f" RETURNING {REPRESENTATION_COLUMNS}"
)
# An authorization that ran out stays 'active' (there is no sweeper) and its partial unique
# index would refuse the same scope again: close it first (review 2026-11-10, finding 6).
_CLOSE_EXPIRED_SQL = text(
    "UPDATE request_engine.party_representations"
    " SET status = 'revoked', revoked_at = clock_timestamp(),"
    " revoked_by_principal_id = :principal_id,"
    " revocation_reason = 'expired; replaced by a new authorization from the holder'"
    " WHERE organization_id = :organization_id"
    " AND representative_party_id = :representative_party_id"
    " AND represented_party_id = :represented_party_id"
    " AND scope_key = :scope_key AND status = 'active'"
    " AND valid_until <= clock_timestamp()"
)
_LOCK_OWN_SQL = text(
    f"SELECT {REPRESENTATION_COLUMNS} FROM request_engine.party_representations"
    " WHERE organization_id = :organization_id AND id = :representation_id"
    " AND represented_party_id = :holder_party_id"
    " AND authority_kind = 'authorized_contact' FOR UPDATE"
)
_REVOKE_SQL = text(
    "UPDATE request_engine.party_representations"
    " SET status = 'revoked', revoked_at = clock_timestamp(),"
    " revoked_by_principal_id = :principal_id, revocation_reason = :reason"
    " WHERE organization_id = :organization_id AND id = :representation_id"
    f" RETURNING {REPRESENTATION_COLUMNS}"
)
_OWN_SQL = text(
    """
    SELECT pr.id, pr.scope_key, pr.authority_kind, pr.grant_source, pr.valid_until,
           pr.revision,
           CASE WHEN pr.represented_party_id = :party_id THEN 'granted' ELSE 'received' END
               AS direction,
           other.id AS other_party_id,
           -- The holder sees the name they gave, never the clinic's record of whoever
           -- holds that number (review 2026-11-10, finding 3).
           CASE WHEN pr.represented_party_id = :party_id
                     AND pr.representative_given_name IS NOT NULL
                THEN pr.representative_given_name
                ELSE other.display_name END AS other_display_name
    FROM request_engine.party_representations pr
    JOIN request_engine.parties other
      ON other.organization_id = pr.organization_id
     AND other.id = CASE WHEN pr.represented_party_id = :party_id
                         THEN pr.representative_party_id
                         ELSE pr.represented_party_id END
    WHERE pr.organization_id = :organization_id
      AND (pr.represented_party_id = :party_id OR pr.representative_party_id = :party_id)
      AND pr.status = 'active'
      AND pr.valid_from <= clock_timestamp()
      AND pr.valid_until > clock_timestamp()
      AND other.active
    ORDER BY direction, other.display_name, pr.scope_key, pr.id
    LIMIT 100
    """
)


def _params(organization_id: UUID, contact: InboundContact) -> dict[str, object]:
    return {
        "organization_id": organization_id,
        "channel": contact.channel,
        "value": contact.normalized_value,
    }


async def _possessor(
    session: AsyncSession, organization_id: UUID, contact: InboundContact, *, lock: bool
) -> RowMapping | None:
    sql = _POSSESSOR_SQL + (" FOR SHARE OF cp, p" if lock else "")
    return (await session.execute(text(sql), _params(organization_id, contact))).mappings().first()


async def _require_holder(
    session: AsyncSession, organization_id: UUID, contact: InboundContact
) -> RowMapping:
    holder = await _possessor(session, organization_id, contact, lock=True)
    if holder is None:
        raise HolderContactRequired()
    return holder


def _grant_receipt(grant: HolderRepresentationGrant) -> dict[str, object]:
    return {
        "representative_party_id": str(grant.representative_party_id),
        "representative_created": grant.representative_created,
        "representations": [representation_to_json(r) for r in grant.representations],
    }


def _grant_replay(data: dict[str, object]) -> HolderRepresentationGrant:
    return HolderRepresentationGrant(
        representative_party_id=UUID(cast(str, data["representative_party_id"])),
        representative_created=bool(data["representative_created"]),
        representations=tuple(
            representation_from_json(item)
            for item in cast(list[dict[str, object]], data["representations"])
        ),
    )


class PostgresHolderRepresentations:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def resolve_holder_grant(
        self, command: GrantRepresentationByHolderCommand
    ) -> HolderGrantResolution:
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            # E5: a command from the holder's number records/refreshes channel possession.
            await session.execute(
                _ATTEST_SQL,
                {
                    **_params(command.organization_id, command.holder_contact),
                    "principal_id": command.principal_id,
                },
            )
            holder = await _possessor(
                session, command.organization_id, command.holder_contact, lock=False
            )
            if holder is None:
                raise HolderContactRequired()
            holder_party_id = cast(UUID, holder["party_id"])
            representative = await _possessor(
                session, command.organization_id, command.representative_contact, lock=False
            )
            if representative is not None:
                representative_party_id: UUID | None = cast(UUID, representative["party_id"])
            else:
                listers = (
                    await session.execute(
                        _LISTERS_SQL,
                        _params(command.organization_id, command.representative_contact),
                    )
                ).all()
                # Several Parties list the number and none holds it: a new person with the
                # name the holder gave, exactly like an unknown number. Answering
                # differently would tell the holder that the clinic knows that number
                # (review 2026-11-10, finding 3); the new Party acts only once it holds
                # its own number.
                representative_party_id = cast(UUID, listers[0][0]) if len(listers) == 1 else None
        if representative_party_id == holder_party_id:
            raise PartyAuthorityInputInvalid("a holder cannot authorize themselves")
        return HolderGrantResolution(
            holder_party_id=holder_party_id, representative_party_id=representative_party_id
        )

    async def grant_by_holder(
        self,
        command: GrantRepresentationByHolderCommand,
        *,
        representative_party_id: UUID,
        representative_created: bool,
    ) -> HolderRepresentationGrant:
        scopes = tuple(sorted(scope.value for scope in command.scopes))
        fingerprint = command_fingerprint(
            _CAPABILITY,
            {
                "operation": "grant",
                "holder_contact": command.holder_contact.audit_details(),
                "representative_contact": command.representative_contact.audit_details(),
                "representative_display_name": command.representative_display_name.strip(),
                "scopes": list(scopes),
                "valid_days": command.valid_days,
            },
        )

        async def mutate(session: AsyncSession, idempotency_id: UUID) -> HolderRepresentationGrant:
            holder = await _require_holder(session, command.organization_id, command.holder_contact)
            holder_party_id = cast(UUID, holder["party_id"])
            if representative_party_id == holder_party_id:
                raise PartyAuthorityInputInvalid("a holder cannot authorize themselves")
            await lock_parties(
                session, command.organization_id, (holder_party_id, representative_party_id)
            )
            provenance = f"holder_channel:contact_point:{holder['contact_point_id']}"
            created: list[PartyRepresentation] = []
            try:
                for scope in scopes:
                    await session.execute(
                        _CLOSE_EXPIRED_SQL,
                        {
                            "organization_id": command.organization_id,
                            "representative_party_id": representative_party_id,
                            "represented_party_id": holder_party_id,
                            "scope_key": scope,
                            "principal_id": command.principal_id,
                        },
                    )
                    row = (
                        (
                            await session.execute(
                                _INSERT_SQL,
                                {
                                    "organization_id": command.organization_id,
                                    "representative_party_id": representative_party_id,
                                    "represented_party_id": holder_party_id,
                                    "scope_key": scope,
                                    "principal_id": command.principal_id,
                                    "provenance": provenance,
                                    "valid_days": command.valid_days,
                                    "given_name": command.representative_display_name.strip(),
                                },
                            )
                        )
                        .mappings()
                        .one()
                    )
                    created.append(representation_from_row(row))
            except IntegrityError as exc:
                if unique_violation(exc, _UNIQUE):
                    raise PartyRepresentationExists(
                        holder_party_id, representative_party_id
                    ) from None
                raise
            for item in created:
                await audit_link(
                    session,
                    organization_id=command.organization_id,
                    principal_id=command.principal_id,
                    capability=_CAPABILITY,
                    aggregate_kind="PartyRepresentation",
                    aggregate_id=item.representation_id,
                    idempotency_id=idempotency_id,
                    details={
                        "operation": "grant",
                        "represented_party_id": item.represented_party_id,
                        "representative_party_id": item.representative_party_id,
                        "representative_created": representative_created,
                        "scope_key": item.scope_key,
                        "authority_kind": item.authority_kind,
                        "grant_source": item.grant_source,
                        "holder_contact_point_id": holder["contact_point_id"],
                        "valid_from": item.valid_from,
                        "valid_until": item.valid_until,
                    },
                )
            grant = HolderRepresentationGrant(
                representative_party_id=representative_party_id,
                representative_created=representative_created,
                representations=tuple(created),
            )
            await complete_idempotency(session, idempotency_id, _grant_receipt(grant))
            return grant

        return await run_authority_command(
            self._session_factory,
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            capability=_CAPABILITY,
            idempotency_key=command.idempotency_key,
            fingerprint=fingerprint,
            replay=_grant_replay,
            mutate=mutate,
        )

    async def revoke_by_holder(
        self, command: RevokeRepresentationByHolderCommand
    ) -> PartyRepresentation:
        reason = (command.reason or _DEFAULT_REVOCATION).strip()
        fingerprint = command_fingerprint(
            _CAPABILITY,
            {
                "operation": "revoke",
                "holder_contact": command.holder_contact.audit_details(),
                "representation_id": command.representation_id,
                "reason": reason,
            },
        )

        async def mutate(session: AsyncSession, idempotency_id: UUID) -> PartyRepresentation:
            holder = await _require_holder(session, command.organization_id, command.holder_contact)
            holder_party_id = cast(UUID, holder["party_id"])
            current = (
                (
                    await session.execute(
                        _LOCK_OWN_SQL,
                        {
                            "organization_id": command.organization_id,
                            "representation_id": command.representation_id,
                            "holder_party_id": holder_party_id,
                        },
                    )
                )
                .mappings()
                .first()
            )
            if current is None:
                raise PartyRepresentationNotFound(holder_party_id, command.representation_id)
            result = representation_from_row(current)
            if result.status == "active":
                result = representation_from_row(
                    (
                        await session.execute(
                            _REVOKE_SQL,
                            {
                                "organization_id": command.organization_id,
                                "representation_id": command.representation_id,
                                "principal_id": command.principal_id,
                                "reason": reason,
                            },
                        )
                    )
                    .mappings()
                    .one()
                )
                await audit_link(
                    session,
                    organization_id=command.organization_id,
                    principal_id=command.principal_id,
                    capability=_CAPABILITY,
                    aggregate_kind="PartyRepresentation",
                    aggregate_id=result.representation_id,
                    idempotency_id=idempotency_id,
                    details={
                        "operation": "revoke",
                        "represented_party_id": result.represented_party_id,
                        "representative_party_id": result.representative_party_id,
                        "scope_key": result.scope_key,
                        "holder_contact_point_id": holder["contact_point_id"],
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
            capability=_CAPABILITY,
            idempotency_key=command.idempotency_key,
            fingerprint=fingerprint,
            replay=lambda data: representation_from_json(
                cast(dict[str, object], data["representation"])
            ),
            mutate=mutate,
        )

    async def list_own(
        self, organization_id: UUID, sender: InboundContact
    ) -> tuple[OwnRepresentation, ...]:
        """Read-only (a query never attests): the sender's current Party, both directions."""

        async with tenant_transaction(self._session_factory, organization_id) as session:
            me = await _possessor(session, organization_id, sender, lock=False)
            if me is None:
                return ()
            rows = (
                (
                    await session.execute(
                        _OWN_SQL, {"organization_id": organization_id, "party_id": me["party_id"]}
                    )
                )
                .mappings()
                .all()
            )
        return tuple(
            OwnRepresentation(
                representation_id=cast(UUID, row["id"]),
                direction=cast(str, row["direction"]),
                other_party_id=cast(UUID, row["other_party_id"]),
                other_display_name=cast(str, row["other_display_name"]),
                scope_key=cast(str, row["scope_key"]),
                authority_kind=cast(str, row["authority_kind"]),
                grant_source=cast(str, row["grant_source"]),
                valid_until=row["valid_until"],
                revision=int(row["revision"]),
            )
            for row in rows
        )
