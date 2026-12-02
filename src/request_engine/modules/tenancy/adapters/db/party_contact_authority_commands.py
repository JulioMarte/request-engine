"""PostgreSQL contact-point classification and possession commands (F1).

`parties.classify_contact_point` sets role / `belongs_to_party_id`;
`parties.verify_contact_possession` records or withdraws staff-attested
possession. READ/LOCK: the Party (and a `belongs_to` Party) `FOR SHARE` in id
order, then the contact point `FOR UPDATE`. VALIDATE in Python; PostgreSQL
backstops possession shape, own/active rules and the one-holder-per-value
partial unique index (concurrent claims: exactly one winner, the loser gets a
typed 409 that never reveals the other Party).
"""

from uuid import UUID

from sqlalchemy import Executable, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.tenancy.adapters.db.party_link_support import (
    audit_link,
    lock_parties,
    run_authority_command,
)
from request_engine.modules.tenancy.adapters.db.party_registry_conflicts import unique_violation
from request_engine.modules.tenancy.adapters.db.party_registry_correction_codec import (
    contact_point_from_row,
    contact_point_to_json,
    replay_contact_point,
)
from request_engine.modules.tenancy.application.commands.classify_party_contact_point import (
    ClassifyPartyContactPointCommand,
)
from request_engine.modules.tenancy.application.commands.party_contact_possession import (
    VerifyContactPossessionCommand,
    WithdrawContactPossessionCommand,
)
from request_engine.modules.tenancy.application.errors import (
    PartyContactPointBelongsToOtherParty,
    PartyContactPointNotFound,
    PartyContactPointPossessionVerified,
    PartyContactPossessionConflict,
)
from request_engine.modules.tenancy.contracts.party_registry import PartyContactPoint
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.idempotency.postgres import command_fingerprint, complete_idempotency

_CLASSIFY_CAPABILITY = "parties.classify_contact_point"
_POSSESSION_CAPABILITY = "parties.verify_contact_possession"
_POSSESSION_HOLDER_UNIQUE = "party_contact_points_possession_holder_uq"
_CONTACT_COLUMNS = (
    "id, party_id, channel, normalized_value, verified, source_kind, active,"
    " role, belongs_to_party_id, possession_verified_at, listed_for_another"
)

_LOCK_CONTACT_SQL = text(
    f"SELECT {_CONTACT_COLUMNS} FROM request_engine.party_contact_points"
    " WHERE organization_id = :organization_id AND id = :contact_point_id"
    " AND party_id = :party_id FOR UPDATE"
)
_CLASSIFY_SQL = text(
    "UPDATE request_engine.party_contact_points"
    " SET role = :role, belongs_to_party_id = :belongs_to_party_id,"
    " updated_at = clock_timestamp()"
    " WHERE organization_id = :organization_id AND id = :contact_point_id"
    f" RETURNING {_CONTACT_COLUMNS}"
)
_VERIFY_POSSESSION_SQL = text(
    "UPDATE request_engine.party_contact_points"
    " SET possession_verified_at = clock_timestamp(), possession_method = 'staff_attested',"
    " possession_verified_by_principal_id = :principal_id,"
    " possession_provenance = :provenance, verified = true, updated_at = clock_timestamp(),"
    # Staff checked it: the number is this Party's own (clears «número de otra persona»
    # and a block left by an earlier withdrawal, migration 0020).
    " listed_for_another = false, possession_blocked_at = NULL"
    " WHERE organization_id = :organization_id AND id = :contact_point_id"
    f" RETURNING {_CONTACT_COLUMNS}"
)
# Withdrawal blocks channel attestation of this value until staff verify a row again: a
# lost or recycled number must not attach to whoever writes from it next (migration 0020).
_WITHDRAW_POSSESSION_SQL = text(
    "UPDATE request_engine.party_contact_points"
    " SET possession_verified_at = NULL, possession_method = NULL,"
    " possession_verified_by_principal_id = NULL, possession_provenance = NULL,"
    " possession_last_attested_at = NULL, possession_blocked_at = clock_timestamp(),"
    " updated_at = clock_timestamp()"
    " WHERE organization_id = :organization_id AND id = :contact_point_id"
    f" RETURNING {_CONTACT_COLUMNS}"
)


async def _lock_contact(
    session: AsyncSession,
    organization_id: UUID,
    party_id: UUID,
    contact_point_id: UUID,
    *,
    require_active: bool = True,
) -> RowMapping:
    row = (
        (
            await session.execute(
                _LOCK_CONTACT_SQL,
                {
                    "organization_id": organization_id,
                    "party_id": party_id,
                    "contact_point_id": contact_point_id,
                },
            )
        )
        .mappings()
        .first()
    )
    if row is None or (require_active and not row["active"]):
        raise PartyContactPointNotFound(party_id, contact_point_id)
    return row


async def _update_contact(
    session: AsyncSession, statement: Executable, params: dict[str, object]
) -> PartyContactPoint:
    row = (await session.execute(statement, params)).mappings().one()
    return contact_point_from_row(row)


async def _finish(
    session: AsyncSession, idempotency_id: UUID, contact: PartyContactPoint
) -> PartyContactPoint:
    await complete_idempotency(
        session, idempotency_id, {"contact_point": contact_point_to_json(contact)}
    )
    return contact


class PostgresPartyContactAuthorityCommands:
    """Staff-only contact classification and possession attestation with replay."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def classify_party_contact_point(
        self, command: ClassifyPartyContactPointCommand
    ) -> PartyContactPoint:
        fingerprint = command_fingerprint(
            _CLASSIFY_CAPABILITY,
            {
                "party_id": command.party_id,
                "contact_point_id": command.contact_point_id,
                "role": command.role.value,
                "belongs_to_party_id": command.belongs_to_party_id,
            },
        )

        async def mutate(session: AsyncSession, idempotency_id: UUID) -> PartyContactPoint:
            parties = (command.party_id,)
            if command.belongs_to_party_id is not None:
                parties = (command.party_id, command.belongs_to_party_id)
            await lock_parties(session, command.organization_id, parties)
            current = await _lock_contact(
                session, command.organization_id, command.party_id, command.contact_point_id
            )
            if (
                command.belongs_to_party_id is not None
                and current["possession_verified_at"] is not None
            ):
                raise PartyContactPointPossessionVerified(
                    command.party_id, command.contact_point_id
                )
            previous = contact_point_from_row(current)
            if (
                previous.role == command.role.value
                and previous.belongs_to_party_id == command.belongs_to_party_id
            ):
                return await _finish(session, idempotency_id, previous)
            updated = await _update_contact(
                session,
                _CLASSIFY_SQL,
                {
                    "organization_id": command.organization_id,
                    "contact_point_id": command.contact_point_id,
                    "role": command.role.value,
                    "belongs_to_party_id": command.belongs_to_party_id,
                },
            )
            await audit_link(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability=_CLASSIFY_CAPABILITY,
                aggregate_kind="Party",
                aggregate_id=command.party_id,
                idempotency_id=idempotency_id,
                details={
                    "contact_point_id": str(command.contact_point_id),
                    "previous_role": previous.role,
                    "role": updated.role,
                    "previous_belongs_to_party_id": previous.belongs_to_party_id,
                    "belongs_to_party_id": updated.belongs_to_party_id,
                },
            )
            return await _finish(session, idempotency_id, updated)

        return await run_authority_command(
            self._session_factory,
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            capability=_CLASSIFY_CAPABILITY,
            idempotency_key=command.idempotency_key,
            fingerprint=fingerprint,
            replay=lambda data: replay_contact_point(
                data, command.party_id, command.contact_point_id
            ),
            mutate=mutate,
        )

    async def verify_contact_possession(
        self, command: VerifyContactPossessionCommand
    ) -> PartyContactPoint:
        fingerprint = command_fingerprint(
            _POSSESSION_CAPABILITY,
            {
                "operation": "verify",
                "party_id": command.party_id,
                "contact_point_id": command.contact_point_id,
                "provenance_reference": command.provenance_reference.strip(),
            },
        )

        async def mutate(session: AsyncSession, idempotency_id: UUID) -> PartyContactPoint:
            await lock_parties(session, command.organization_id, (command.party_id,))
            current = await _lock_contact(
                session, command.organization_id, command.party_id, command.contact_point_id
            )
            if current["belongs_to_party_id"] is not None:
                raise PartyContactPointBelongsToOtherParty(
                    command.party_id, command.contact_point_id
                )
            if current["possession_verified_at"] is not None:
                return await _finish(session, idempotency_id, contact_point_from_row(current))
            try:
                updated = await _update_contact(
                    session,
                    _VERIFY_POSSESSION_SQL,
                    {
                        "organization_id": command.organization_id,
                        "contact_point_id": command.contact_point_id,
                        "principal_id": command.principal_id,
                        "provenance": command.provenance_reference.strip(),
                    },
                )
            except IntegrityError as exc:
                if unique_violation(exc, _POSSESSION_HOLDER_UNIQUE):
                    raise PartyContactPossessionConflict(
                        command.party_id, command.contact_point_id
                    ) from None
                raise
            await audit_link(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability=_POSSESSION_CAPABILITY,
                aggregate_kind="Party",
                aggregate_id=command.party_id,
                idempotency_id=idempotency_id,
                details={
                    "operation": "verify_possession",
                    "contact_point_id": str(command.contact_point_id),
                    "channel": updated.channel,
                    "possession_method": "staff_attested",
                    "provenance_reference": command.provenance_reference.strip(),
                    "previously_verified": bool(current["verified"]),
                },
            )
            return await _finish(session, idempotency_id, updated)

        return await run_authority_command(
            self._session_factory,
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            capability=_POSSESSION_CAPABILITY,
            idempotency_key=command.idempotency_key,
            fingerprint=fingerprint,
            replay=lambda data: replay_contact_point(
                data, command.party_id, command.contact_point_id
            ),
            mutate=mutate,
        )

    async def withdraw_contact_possession(
        self, command: WithdrawContactPossessionCommand
    ) -> PartyContactPoint:
        fingerprint = command_fingerprint(
            _POSSESSION_CAPABILITY,
            {
                "operation": "withdraw",
                "party_id": command.party_id,
                "contact_point_id": command.contact_point_id,
                "reason": command.reason.strip(),
            },
        )

        async def mutate(session: AsyncSession, idempotency_id: UUID) -> PartyContactPoint:
            # Withdrawal must stay possible after the Party or contact was retired.
            await lock_parties(
                session, command.organization_id, (command.party_id,), require_active=False
            )
            current = await _lock_contact(
                session,
                command.organization_id,
                command.party_id,
                command.contact_point_id,
                require_active=False,
            )
            if current["possession_verified_at"] is None:
                return await _finish(session, idempotency_id, contact_point_from_row(current))
            updated = await _update_contact(
                session,
                _WITHDRAW_POSSESSION_SQL,
                {
                    "organization_id": command.organization_id,
                    "contact_point_id": command.contact_point_id,
                },
            )
            await audit_link(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability=_POSSESSION_CAPABILITY,
                aggregate_kind="Party",
                aggregate_id=command.party_id,
                idempotency_id=idempotency_id,
                details={
                    "operation": "withdraw_possession",
                    "contact_point_id": str(command.contact_point_id),
                    "channel": updated.channel,
                    "reason": command.reason.strip(),
                    "withdrawn_possession_verified_at": current["possession_verified_at"],
                },
            )
            return await _finish(session, idempotency_id, updated)

        return await run_authority_command(
            self._session_factory,
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            capability=_POSSESSION_CAPABILITY,
            idempotency_key=command.idempotency_key,
            fingerprint=fingerprint,
            replay=lambda data: replay_contact_point(
                data, command.party_id, command.contact_point_id
            ),
            mutate=mutate,
        )
