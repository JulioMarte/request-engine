"""PostgreSQL T2 platform profile of the subject (S0d ``subject_channel_consent``).

Status (read only, never attests): the sender's keyed fingerprint against the S0d alias
index through ``subject_profile_status_v1``, plus this tenant's own rows for the number.
Save / adopt / revoke: one idempotent tenant transaction each.

* save: attest the sender (E5) → LOCK the possessing contact point and its Party FOR SHARE
  → ``save_subject_profile_v1`` (S0d advisory locks, alias, subject profile, binding) →
  consent fact → audit.
* adopt: the value must be trusted and listed by nobody here (a first-time sender) →
  ``claim_subject_profile_v1`` (advisory locks, fresh, not bound here, refreshes the
  profile's attestation) → register a normal local Party with the profile's name and the
  sender's number as its own → attest (E5: it is now the single own lister) →
  ``bind_subject_profile_v1`` → consent fact → audit. Any reason it cannot happen raises the
  same ``SubjectProfileUnavailable`` and rolls everything back.
* revoke: ``revoke_subject_profile_v1`` (silent) → consent fact → audit.

Audit details carry the proof, the consented fields and the message id; never the source
organization, never a fingerprint, never the consent text's personal data beyond itself.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.tenancy.adapters.db.party_registration_write import (
    write_registered_party,
)
from request_engine.modules.tenancy.application.commands.register_party import RegisterPartyCommand
from request_engine.modules.tenancy.application.identity_exchange_errors import (
    IdentityExchangeIdentityConflict,
    IdentityExchangeUnavailable,
    SubjectHolderRequired,
    SubjectProfileUnavailable,
)
from request_engine.modules.tenancy.application.subject_profile import (
    CONSENTED_FIELDS,
    PROOF_KIND,
    SubjectProfileAdopted,
    SubjectProfileCommand,
    SubjectProfileQuery,
    SubjectProfileSaved,
    SubjectProfileStatus,
)
from request_engine.modules.tenancy.contracts.party_kind import PartyKind
from request_engine.modules.tenancy.contracts.party_registry import PartyContactPointInput
from request_engine.modules.tenancy.domain.identity_exchange import subject_channel_fingerprint
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.security.inbound_contact import InboundContact

_CAPABILITY = "identity_exchange.subject_consent"


def _is_unique(exc: IntegrityError) -> bool:
    return getattr(exc.orig, "sqlstate", None) == "23505"


_UNTRUSTED_SQL = text(
    "SELECT request_engine.contact_value_untrusted(:organization_id, :channel, :value)"
)
_LISTED_HERE_SQL = text(
    """
    SELECT EXISTS (
        SELECT 1 FROM request_engine.party_contact_points cp
        JOIN request_engine.parties p
          ON p.organization_id = cp.organization_id AND p.id = cp.party_id
        WHERE cp.organization_id = :organization_id AND cp.channel = :channel
          AND cp.normalized_value = :value AND cp.active AND p.active)
    """
)
_POSSESSOR_SQL = """
    SELECT cp.id AS contact_point_id, cp.party_id
    FROM request_engine.party_contact_points cp
    JOIN request_engine.parties p
      ON p.organization_id = cp.organization_id AND p.id = cp.party_id
    WHERE cp.organization_id = :organization_id AND cp.channel = :channel
      AND cp.normalized_value = :value
      AND cp.possession_verified_at IS NOT NULL
      AND request_engine.contact_possession_is_current(
              cp.possession_method, cp.possession_last_attested_at)
      AND cp.active AND cp.belongs_to_party_id IS NULL AND p.active
"""
_ATTEST_SQL = text(
    "SELECT request_engine.attest_inbound_contact_possession("
    ":organization_id, :channel, :value, :principal_id)"
)
_STATUS_SQL = text(
    "SELECT profile_fresh, bound_here "
    "FROM request_engine.subject_profile_status_v1(:fingerprint, :principal_id)"
)
_SAVE_SQL = text(
    "SELECT request_engine.save_subject_profile_v1(:party_id, :fingerprint, :principal_id)"
)
_CLAIM_SQL = text(
    "SELECT portable_party_id, display_name "
    "FROM request_engine.claim_subject_profile_v1(:fingerprint, :principal_id)"
)
_BIND_SQL = text(
    "SELECT request_engine.bind_subject_profile_v1(:portable_party_id, :party_id, :principal_id)"
)
_REVOKE_SQL = text("SELECT request_engine.revoke_subject_profile_v1(:fingerprint, :principal_id)")
_CONSENT_SQL = text(
    """
    INSERT INTO request_engine.subject_identity_consents
        (organization_id, party_id, kind, contact_channel, contact_value, consent_text,
         consent_message_id, consented_at, recorded_by_principal_id)
    VALUES (:organization_id, :party_id, :kind, :channel, :value, :consent_text,
            :consent_message_id, :consented_at, :principal_id)
    RETURNING id
    """
)


def _contact(organization_id: UUID, sender: InboundContact) -> dict[str, object]:
    return {
        "organization_id": organization_id,
        "channel": sender.channel,
        "value": sender.normalized_value,
    }


class PostgresSubjectProfiles:
    def __init__(self, session_factory: SessionFactory, fingerprint_key: bytes | None) -> None:
        self._session_factory = session_factory
        self._key = fingerprint_key

    def _fingerprint(self, sender: InboundContact) -> str:
        try:
            return subject_channel_fingerprint(self._key, sender.channel, sender.normalized_value)
        except RuntimeError as error:
            raise IdentityExchangeUnavailable(str(error)) from None

    async def status(self, query: SubjectProfileQuery) -> SubjectProfileStatus:
        if query.sender.channel != "whatsapp":
            return SubjectProfileStatus(reuse_available=False, save_available=False)
        fingerprint = self._fingerprint(query.sender)
        params = _contact(query.organization_id, query.sender)
        async with tenant_transaction(self._session_factory, query.organization_id) as session:
            if (await session.execute(_UNTRUSTED_SQL, params)).scalar_one():
                return SubjectProfileStatus(reuse_available=False, save_available=False)
            listed = bool((await session.execute(_LISTED_HERE_SQL, params)).scalar_one())
            holder = (await session.execute(text(_POSSESSOR_SQL), params)).first() is not None
            row = (
                await session.execute(
                    _STATUS_SQL, {"fingerprint": fingerprint, "principal_id": query.principal_id}
                )
            ).one()
        fresh, bound_here = bool(row[0]), bool(row[1])
        return SubjectProfileStatus(
            reuse_available=fresh and not bound_here and not listed,
            save_available=holder and not fresh,
        )

    async def _consent(
        self,
        session: AsyncSession,
        command: SubjectProfileCommand,
        *,
        kind: str,
        party_id: UUID | None,
    ) -> UUID:
        return cast(
            UUID,
            (
                await session.execute(
                    _CONSENT_SQL,
                    {
                        **_contact(command.organization_id, command.sender),
                        "party_id": party_id,
                        "kind": kind,
                        "consent_text": command.consent.text,
                        "consent_message_id": command.consent.message_id,
                        "consented_at": command.consent.consented_at or datetime.now(UTC),
                        "principal_id": command.principal_id,
                    },
                )
            ).scalar_one(),
        )

    async def _begin(
        self, session: AsyncSession, command: SubjectProfileCommand, operation: str
    ) -> tuple[UUID, Mapping[str, object] | None]:
        fingerprint = command_fingerprint(
            _CAPABILITY,
            {
                "operation": operation,
                "sender": command.sender.audit_details(),
                "consent_text": command.consent.text,
                "consent_message_id": command.consent.message_id,
            },
        )
        idempotency_id, replay = await acquire_idempotency(
            session,
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            capability=_CAPABILITY,
            idempotency_key=command.idempotency_key,
            fingerprint=fingerprint,
        )
        return idempotency_id, replay

    async def _audit(
        self,
        session: AsyncSession,
        command: SubjectProfileCommand,
        *,
        operation: str,
        aggregate_id: UUID,
        idempotency_id: UUID,
        details: dict[str, object],
    ) -> None:
        await append_audit(
            session,
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            command_name=f"identity_exchange.subject_{operation}",
            aggregate_kind="SubjectIdentityConsent",
            aggregate_id=aggregate_id,
            idempotency_id=idempotency_id,
            details={
                "operation": operation,
                "proof_kind": PROOF_KIND,
                "consent_message_id": command.consent.message_id,
                **details,
            },
        )

    async def save(self, command: SubjectProfileCommand) -> SubjectProfileSaved:
        fingerprint = self._fingerprint(command.sender)
        params = _contact(command.organization_id, command.sender)
        try:
            async with tenant_transaction(
                self._session_factory, command.organization_id
            ) as session:
                idempotency_id, replay = await self._begin(session, command, "save")
                if replay is not None:
                    return SubjectProfileSaved(party_id=UUID(str(replay["party_id"])))
                await session.execute(_ATTEST_SQL, {**params, "principal_id": command.principal_id})
                holder = (
                    (await session.execute(text(_POSSESSOR_SQL + " FOR SHARE OF cp, p"), params))
                    .mappings()
                    .first()
                )
                if holder is None:
                    raise SubjectHolderRequired(
                        "the sender does not hold a verified number of their own here"
                    )
                party_id = cast(UUID, holder["party_id"])
                await session.execute(
                    _SAVE_SQL,
                    {
                        "party_id": party_id,
                        "fingerprint": fingerprint,
                        "principal_id": command.principal_id,
                    },
                )
                consent_id = await self._consent(
                    session, command, kind="profile_save", party_id=party_id
                )
                await self._audit(
                    session,
                    command,
                    operation="save",
                    aggregate_id=consent_id,
                    idempotency_id=idempotency_id,
                    details={
                        "party_id": str(party_id),
                        "contact_point_id": str(holder["contact_point_id"]),
                        "consented_fields": list(CONSENTED_FIELDS),
                    },
                )
                await complete_idempotency(session, idempotency_id, {"party_id": str(party_id)})
                return SubjectProfileSaved(party_id=party_id)
        except IntegrityError as exc:
            if _is_unique(exc):
                raise IdentityExchangeIdentityConflict(
                    "the number belongs to another portable identity"
                ) from None
            raise

    async def adopt(self, command: SubjectProfileCommand) -> SubjectProfileAdopted:
        fingerprint = self._fingerprint(command.sender)
        params = _contact(command.organization_id, command.sender)
        try:
            async with tenant_transaction(
                self._session_factory, command.organization_id
            ) as session:
                idempotency_id, replay = await self._begin(session, command, "adopt")
                if replay is not None:
                    return SubjectProfileAdopted(
                        party_id=UUID(str(replay["party_id"])),
                        display_name=str(replay["display_name"]),
                    )
                if (await session.execute(_UNTRUSTED_SQL, params)).scalar_one() or (
                    await session.execute(_LISTED_HERE_SQL, params)
                ).scalar_one():
                    raise SubjectProfileUnavailable("no reusable platform profile")
                claimed = (
                    (
                        await session.execute(
                            _CLAIM_SQL,
                            {"fingerprint": fingerprint, "principal_id": command.principal_id},
                        )
                    )
                    .mappings()
                    .first()
                )
                if claimed is None:
                    raise SubjectProfileUnavailable("no reusable platform profile")
                display_name = cast(str, claimed["display_name"])
                party = await write_registered_party(
                    session,
                    RegisterPartyCommand(
                        organization_id=command.organization_id,
                        principal_id=command.principal_id,
                        party_kind=PartyKind.PERSON,
                        display_name=display_name,
                        source_kind=command.source_kind,
                        idempotency_key=command.idempotency_key,
                        contact_points=(
                            PartyContactPointInput(
                                command.sender.channel, command.sender.normalized_value, False
                            ),
                        ),
                        platform=command.platform,
                        technical_principal_id=command.technical_principal_id,
                    ),
                    command_name=f"{_CAPABILITY}:adopt",
                    idempotency_id=idempotency_id,
                    audit_details={"proof_kind": PROOF_KIND},
                )
                await session.execute(_ATTEST_SQL, {**params, "principal_id": command.principal_id})
                await session.execute(
                    _BIND_SQL,
                    {
                        "portable_party_id": claimed["portable_party_id"],
                        "party_id": party.party_id,
                        "principal_id": command.principal_id,
                    },
                )
                consent_id = await self._consent(
                    session, command, kind="profile_reuse", party_id=party.party_id
                )
                await self._audit(
                    session,
                    command,
                    operation="adopt",
                    aggregate_id=consent_id,
                    idempotency_id=idempotency_id,
                    details={
                        "party_id": str(party.party_id),
                        "consented_fields": list(CONSENTED_FIELDS),
                    },
                )
                await complete_idempotency(
                    session,
                    idempotency_id,
                    {"party_id": str(party.party_id), "display_name": display_name},
                )
                return SubjectProfileAdopted(party_id=party.party_id, display_name=display_name)
        except IntegrityError as exc:
            # A concurrent adoption of the same profile here won: one outcome for all reasons.
            if _is_unique(exc):
                raise SubjectProfileUnavailable("no reusable platform profile") from None
            raise

    async def revoke(self, command: SubjectProfileCommand) -> None:
        fingerprint = self._fingerprint(command.sender)
        params = _contact(command.organization_id, command.sender)
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idempotency_id, replay = await self._begin(session, command, "revoke")
            if replay is not None:
                return
            await session.execute(
                _REVOKE_SQL, {"fingerprint": fingerprint, "principal_id": command.principal_id}
            )
            holder = (await session.execute(text(_POSSESSOR_SQL), params)).mappings().first()
            party_id = cast(UUID, holder["party_id"]) if holder is not None else None
            consent_id = await self._consent(
                session, command, kind="profile_revoke", party_id=party_id
            )
            await self._audit(
                session,
                command,
                operation="revoke",
                aggregate_id=consent_id,
                idempotency_id=idempotency_id,
                details={"party_id": str(party_id) if party_id else None},
            )
            await complete_idempotency(session, idempotency_id, {"status": "accepted"})
