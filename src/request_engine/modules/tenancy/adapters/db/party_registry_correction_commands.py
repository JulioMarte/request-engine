"""PostgreSQL `parties.rename` and `parties.add_document` command adapters.

`parties.add_document` from a chat (``holder_contact`` set, owner decision 2026-11-24):
LOCK the sender's evidence rows ``FOR SHARE`` (``party_sender_authority``), then the
Party ``FOR UPDATE``; VALIDATE against the Party's active documents and the tenant's
value index: the same value again returns the stored document without a new revision,
another value of the same kind is a 409 ``party_has_other_document`` and a value another
Party holds is a 409 ``value_held_by_other_party`` that never names that Party; WRITE
one subject-attributed row; EMIT the revision, audit (with the sender evidence) and the
idempotency receipt. The unique indexes stay the race backstop.
"""

from typing import Never
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.tenancy.adapters.db.party_correction_records import finish_party_state
from request_engine.modules.tenancy.adapters.db.party_correction_support import (
    party_state,
    run_correction,
)
from request_engine.modules.tenancy.adapters.db.party_registry_codec import party_to_json
from request_engine.modules.tenancy.adapters.db.party_registry_conflicts import (
    raise_added_document_conflict,
)
from request_engine.modules.tenancy.adapters.db.party_registry_correction_codec import (
    replay_document,
    replay_party,
)
from request_engine.modules.tenancy.adapters.db.party_registry_rows import single_document_row
from request_engine.modules.tenancy.adapters.db.party_registry_store import (
    insert_documents,
    lock_party,
)
from request_engine.modules.tenancy.adapters.db.party_registry_views import (
    document_by_id,
    document_by_identity,
)
from request_engine.modules.tenancy.adapters.db.party_sender_authority import (
    require_sender_may_record_for,
)
from request_engine.modules.tenancy.application.commands import add_party_document, rename_party
from request_engine.modules.tenancy.application.errors import (
    HolderContactRequired,
    PartyDocumentConflict,
    PartyNotFound,
)
from request_engine.modules.tenancy.contracts.party_registry import (
    PartyDocumentInput,
    PartyIdentityDocument,
    RegisteredParty,
)
from request_engine.modules.tenancy.domain.party_subject_identity import (
    require_document_party_kind,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.idempotency.postgres import command_fingerprint, complete_idempotency

_RENAME_CAPABILITY = "parties.rename"
_ADD_DOCUMENT_CAPABILITY = "parties.add_document"
_VALUE_HELD_ELSEWHERE_SQL = text(
    """
    SELECT 1 FROM request_engine.party_identity_documents
    WHERE organization_id = :organization_id
      AND kind = :kind
      AND authority IS NOT DISTINCT FROM :authority
      AND normalized_value = :value
      AND party_id <> :party_id
      AND active
    LIMIT 1
    """
)
_RENAME_PARTY_SQL = text(
    "UPDATE request_engine.parties SET display_name = :display_name, "
    "updated_at = clock_timestamp() WHERE organization_id = :organization_id AND id = :party_id"
)


_ATTEST_SQL = text(
    "SELECT request_engine.attest_inbound_contact_possession("
    ":organization_id, :channel, :value, :principal_id)"
)
# The renamed Party must currently hold the sender's own number (possession current, own,
# active); locked FOR SHARE before the Party, the same order as holder grants.
_SENDER_HOLDS_SQL = text(
    """
    SELECT cp.id
    FROM request_engine.party_contact_points cp
    WHERE cp.organization_id = :organization_id
      AND cp.party_id = :party_id
      AND cp.channel = :channel
      AND cp.normalized_value = :value
      AND cp.possession_verified_at IS NOT NULL
      AND request_engine.contact_possession_is_current(
              cp.possession_method, cp.possession_last_attested_at)
      AND cp.active
      AND cp.belongs_to_party_id IS NULL
    FOR SHARE OF cp
    """
)


async def _require_sender_holds(
    session: AsyncSession, command: rename_party.RenamePartyCommand
) -> None:
    """A rename from a channel adapter only touches the sender's own record (finding 4)."""

    contact = command.holder_contact
    if contact is None:
        return
    params = {
        "organization_id": command.organization_id,
        "channel": contact.channel,
        "value": contact.normalized_value,
    }
    # E5: a command from the number first records/refreshes its channel possession.
    await session.execute(_ATTEST_SQL, {**params, "principal_id": command.principal_id})
    held = (
        await session.execute(_SENDER_HOLDS_SQL, {**params, "party_id": command.party_id})
    ).first()
    if held is None:
        raise HolderContactRequired()


async def _chat_document_precheck(
    session: AsyncSession,
    command: add_party_document.AddPartyDocumentCommand,
    state: RegisteredParty,
) -> PartyIdentityDocument | None:
    """Return the stored document when the sender repeats it; refuse a conflict."""

    authority = command.authority or ""
    same = document_by_identity(state, command.kind, authority, command.value)
    if same is not None:
        return same
    if any(
        document.kind == command.kind and (document.authority or "") == authority
        for document in state.documents
    ):
        raise PartyDocumentConflict(
            "party already holds an active document for this kind and authority",
            existing_party_id=command.party_id,
            conflict="party_has_other_document",
        )
    held = (
        await session.execute(
            _VALUE_HELD_ELSEWHERE_SQL,
            {
                "organization_id": command.organization_id,
                "kind": command.kind,
                "authority": command.authority,
                "value": command.value,
                "party_id": command.party_id,
            },
        )
    ).first()
    if held is not None:
        raise PartyDocumentConflict(
            "identity document value already registered for another party",
            conflict="value_held_by_other_party",
        )
    return None


class PostgresPartyCorrectionCommands:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def rename_party(self, command: rename_party.RenamePartyCommand) -> RegisteredParty:
        fingerprint = command_fingerprint(
            _RENAME_CAPABILITY,
            {"party_id": command.party_id, "display_name": command.display_name},
        )

        async def mutate(session: AsyncSession, idempotency_id: UUID) -> RegisteredParty:
            if command.holder_contact is not None:
                await _require_sender_holds(session, command)
            await lock_party(session, command.organization_id, command.party_id)
            await session.execute(
                _RENAME_PARTY_SQL,
                {
                    "organization_id": command.organization_id,
                    "party_id": command.party_id,
                    "display_name": command.display_name,
                },
            )
            return await finish_party_state(
                session,
                command,
                _RENAME_CAPABILITY,
                idempotency_id,
                {"display_name": command.display_name},
            )

        return await run_correction(
            self._session_factory, command, _RENAME_CAPABILITY, fingerprint, replay_party, mutate
        )

    async def add_party_document(
        self, command: add_party_document.AddPartyDocumentCommand
    ) -> PartyIdentityDocument:
        authority = command.authority or ""
        document = PartyDocumentInput(command.kind, command.value, command.authority)
        sender = command.holder_contact
        fingerprint_values: dict[str, object] = {
            "party_id": command.party_id,
            "kind": command.kind,
            "authority": command.authority,
            "value": command.value,
        }
        if sender is not None:
            # One agent Principal serves every chat: a key replayed for another sender
            # is a different command, never somebody else's receipt.
            fingerprint_values["holder_contact"] = sender.audit_details()
        fingerprint = command_fingerprint(_ADD_DOCUMENT_CAPABILITY, fingerprint_values)

        async def mutate(session: AsyncSession, idempotency_id: UUID) -> PartyIdentityDocument:
            evidence: dict[str, object] = {}
            if sender is not None:
                evidence = await require_sender_may_record_for(
                    session,
                    organization_id=command.organization_id,
                    principal_id=command.principal_id,
                    party_id=command.party_id,
                    contact=sender,
                )
            party_kind = await lock_party(session, command.organization_id, command.party_id)
            require_document_party_kind(party_kind, command.kind)
            if sender is not None:
                current = await party_state(session, command.organization_id, command.party_id)
                repeated = await _chat_document_precheck(session, command, current)
                if repeated is not None:
                    await complete_idempotency(
                        session, idempotency_id, {"party": party_to_json(current)}
                    )
                    return repeated
            inserted = await insert_documents(session, single_document_row(command))
            state = await finish_party_state(
                session,
                command,
                _ADD_DOCUMENT_CAPABILITY,
                idempotency_id,
                {
                    "kind": command.kind,
                    "authority": command.authority,
                    "normalized_value": command.value,
                    **evidence,
                },
            )
            added = document_by_id(state, UUID(str(inserted[0]["id"])))
            if added is None:
                raise PartyNotFound(command.party_id)
            return added

        async def on_conflict(exc: IntegrityError) -> Never:
            await raise_added_document_conflict(
                self._session_factory,
                command.organization_id,
                command.party_id,
                document,
                exc,
            )

        return await run_correction(
            self._session_factory,
            command,
            _ADD_DOCUMENT_CAPABILITY,
            fingerprint,
            lambda data: replay_document(
                data, command.kind, authority, command.value, command.party_id
            ),
            mutate,
            on_conflict,
        )
