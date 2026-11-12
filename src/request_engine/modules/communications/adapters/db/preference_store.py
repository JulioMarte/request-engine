"""Recipient preferences on PostgreSQL (N2): record, read, and apply them.

* ``PostgresCommunicationPreferences``: the in-transaction contract other modules use
  (Receivables records staff opt-outs and reads the explicit billing choice).
* ``PostgresPreferenceCheck``: the step-fire hook (``PreferenceCheck``).
* ``dispatch_refusal``: the dispatch-path hook (``prepare_dispatch``) for every task of a
  catalog purpose: whole-category refusal cancels a not-yet-attempted task; refused
  channels are removed from its ladder.
* ``PostgresPreferenceCommands``: holder (``X-RE-Inbound-Contact``) and staff operations.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.communications.application.commands.communication_preferences import (
    CategoryState,
    PartyPreferences,
    PreferenceChoice,
    PreferenceRecord,
)
from request_engine.modules.communications.application.errors import PreferenceSubjectNotFound
from request_engine.modules.communications.domain.preferences import (
    SWITCHABLE_CATEGORIES,
    category_refusal,
    purpose_category,
    refused_channels,
)
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, actor_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.inbound_contact import InboundContact

# The Parties the attested sender currently IS (possession-verified own contact point),
# the same definition as receivables_list_mine / appointments holder_contact.
_SENDER_PARTIES = """
    SELECT cp.party_id
      FROM request_engine.party_contact_points cp
      JOIN request_engine.parties p ON p.organization_id = cp.organization_id
                                   AND p.id = cp.party_id
     WHERE cp.organization_id = :org AND cp.channel = :channel
       AND cp.normalized_value = :value
       AND cp.possession_verified_at IS NOT NULL
       AND request_engine.contact_possession_is_current(
               cp.possession_method, cp.possession_last_attested_at)
       AND cp.active AND cp.belongs_to_party_id IS NULL AND p.active
"""
_COLUMNS = "category, channel, opted_in, consent_source, consent_at, evidence, revision"


async def choices(
    session: AsyncSession, organization_id: UUID, party_id: UUID, category: str
) -> dict[str, bool]:
    rows = (
        await session.execute(
            text(
                "SELECT channel, opted_in FROM request_engine.communication_preferences "
                "WHERE organization_id = :org AND party_id = :party AND category = :category"
            ),
            {"org": organization_id, "party": party_id, "category": category},
        )
    ).all()
    return {str(row[0]): bool(row[1]) for row in rows}


async def record_choice(
    session: AsyncSession,
    *,
    organization_id: UUID,
    party_id: UUID,
    category: str,
    channel: str,
    opted_in: bool,
    consent_source: str,
    evidence: str | None,
    principal_id: UUID,
) -> int:
    """Upsert under the row lock; an identical choice keeps its revision and date."""

    params = {
        "org": organization_id,
        "party": party_id,
        "category": category,
        "channel": channel,
        "opted_in": opted_in,
        "source": consent_source,
        "evidence": evidence,
        "principal": principal_id,
    }
    current = (
        (
            await session.execute(
                text(
                    "SELECT opted_in, consent_source, evidence, revision "
                    "FROM request_engine.communication_preferences "
                    "WHERE organization_id = :org AND party_id = :party "
                    "AND category = :category AND channel = :channel FOR UPDATE"
                ),
                params,
            )
        )
        .mappings()
        .first()
    )
    if current is None:
        inserted = (
            await session.execute(
                text(
                    """
                    INSERT INTO request_engine.communication_preferences (
                        organization_id, party_id, category, channel, opted_in,
                        consent_source, consent_at, evidence, recorded_by_principal_id
                    ) VALUES (
                        :org, :party, :category, :channel, :opted_in, :source,
                        clock_timestamp(), :evidence, :principal
                    )
                    ON CONFLICT (organization_id, party_id, category, channel) DO NOTHING
                    RETURNING revision
                    """
                ),
                params,
            )
        ).scalar_one_or_none()
        if inserted is not None:
            return int(inserted)
        return await record_choice(
            session,
            organization_id=organization_id,
            party_id=party_id,
            category=category,
            channel=channel,
            opted_in=opted_in,
            consent_source=consent_source,
            evidence=evidence,
            principal_id=principal_id,
        )
    if (
        current["opted_in"] == opted_in
        and current["consent_source"] == consent_source
        and current["evidence"] == evidence
    ):
        return int(current["revision"])
    return int(
        (
            await session.execute(
                text(
                    """
                    UPDATE request_engine.communication_preferences
                       SET opted_in = :opted_in, consent_source = :source,
                           consent_at = clock_timestamp(), evidence = :evidence,
                           recorded_by_principal_id = :principal,
                           revision = revision + 1, updated_at = clock_timestamp()
                     WHERE organization_id = :org AND party_id = :party
                       AND category = :category AND channel = :channel
                    RETURNING revision
                    """
                ),
                params,
            )
        ).scalar_one()
    )


class PostgresCommunicationPreferences:
    """``CommunicationPreferences`` contract (caller's transaction)."""

    async def record_choice(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        party_id: UUID,
        category: str,
        channel: str,
        opted_in: bool,
        consent_source: str,
        evidence: str | None,
        principal_id: UUID,
    ) -> int:
        return await record_choice(
            cast(AsyncSession, transaction),
            organization_id=organization_id,
            party_id=party_id,
            category=category,
            channel=channel,
            opted_in=opted_in,
            consent_source=consent_source,
            evidence=evidence,
            principal_id=principal_id,
        )

    async def explicit_choice(
        self, transaction: object, *, organization_id: UUID, party_id: UUID, category: str
    ) -> bool | None:
        found = await choices(cast(AsyncSession, transaction), organization_id, party_id, category)
        return found.get("*")


class PostgresPreferenceCheck:
    """``PreferenceCheck`` at step fire: the whole category refused -> skip."""

    async def refusal(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        recipient_party_id: UUID,
        purpose: str,
    ) -> str | None:
        category = purpose_category(purpose)
        if category is None or category not in SWITCHABLE_CATEGORIES:
            return None
        found = await choices(
            cast(AsyncSession, transaction), organization_id, recipient_party_id, category
        )
        return category_refusal(category, found)


async def dispatch_refusal(
    session: AsyncSession, organization_id: UUID, task: RowMapping, channels: Collection[str]
) -> tuple[str | None, frozenset[str]]:
    """(whole-category refusal, refused channels of ``channels``) for a task."""

    category = purpose_category(str(task["purpose"]))
    if category is None or category not in SWITCHABLE_CATEGORIES:
        return None, frozenset()
    found = await choices(
        session, organization_id, cast(UUID, task["recipient_party_id"]), category
    )
    return category_refusal(category, found), refused_channels(category, found, channels)


async def _party_preferences(
    session: AsyncSession, organization_id: UUID, party_id: UUID
) -> PartyPreferences:
    rows = (
        (
            await session.execute(
                text(
                    f"SELECT {_COLUMNS} FROM request_engine.communication_preferences "
                    "WHERE organization_id = :org AND party_id = :party "
                    "ORDER BY category, channel"
                ),
                {"org": organization_id, "party": party_id},
            )
        )
        .mappings()
        .all()
    )
    records = [_record(row) for row in rows]
    categories: list[CategoryState] = []
    for category in SWITCHABLE_CATEGORIES:
        mine = tuple(record for record in records if record.category == category)
        decided = {record.channel: record.opted_in for record in mine}
        categories.append(
            CategoryState(category, category_refusal(category, decided) is None, mine)
        )
    return PartyPreferences(party_id, tuple(categories))


def _record(row: RowMapping) -> PreferenceRecord:
    return PreferenceRecord(
        category=str(row["category"]),
        channel=str(row["channel"]),
        opted_in=bool(row["opted_in"]),
        consent_source=str(row["consent_source"]),
        consent_at=cast(datetime, row["consent_at"]),
        evidence=cast(str | None, row["evidence"]),
        revision=int(row["revision"]),
    )


class PostgresPreferenceCommands:
    """Holder and staff preference operations (``PreferenceHandler``)."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def list_mine(
        self, actor: ActorContext, sender: InboundContact
    ) -> tuple[PartyPreferences, ...]:
        async with actor_transaction(self._session_factory, actor) as session:
            parties = await _sender_parties(session, actor.organization_id, sender)
            return tuple(
                [await _party_preferences(session, actor.organization_id, p) for p in parties]
            )

    async def set_mine(
        self, actor: ActorContext, sender: InboundContact, choice: PreferenceChoice
    ) -> tuple[PartyPreferences, ...]:
        """The sender's own choice, for every Party the sender currently is; the consent
        source is ``patient_chat`` and the evidence names the attested sender."""

        org = actor.organization_id
        evidence = f"{sender.channel}:{sender.normalized_value}"
        if choice.evidence:
            evidence = f"{evidence} {choice.evidence}"[:500]
        scope = "communications.set_own_preference"
        async with actor_transaction(self._session_factory, actor) as session:
            parties = await _sender_parties(session, org, sender)
            if not parties:
                raise PreferenceSubjectNotFound("holder_not_found")
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                capability=scope,
                idempotency_key=choice.idempotency_key,
                fingerprint=command_fingerprint(
                    scope, {**_fingerprint(choice), "sender": evidence}
                ),
            )
            if replay is None:
                for party in parties:
                    revision = await record_choice(
                        session,
                        organization_id=org,
                        party_id=party,
                        category=choice.category,
                        channel=choice.channel,
                        opted_in=choice.opted_in,
                        consent_source="patient_chat",
                        evidence=evidence,
                        principal_id=actor.principal_id,
                    )
                    await _audit(session, actor, party, choice, revision, idempotency_id)
                await complete_idempotency(session, idempotency_id, {"parties": len(parties)})
            return tuple([await _party_preferences(session, org, p) for p in parties])

    async def read_for_party(self, actor: ActorContext, party_id: UUID) -> PartyPreferences:
        async with actor_transaction(self._session_factory, actor) as session:
            await _require_party(session, actor.organization_id, party_id)
            return await _party_preferences(session, actor.organization_id, party_id)

    async def set_for_party(
        self, actor: ActorContext, party_id: UUID, choice: PreferenceChoice
    ) -> PartyPreferences:
        org = actor.organization_id
        scope = "communications.set_party_preference"
        async with actor_transaction(self._session_factory, actor) as session:
            await _require_party(session, org, party_id)
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                capability=scope,
                idempotency_key=choice.idempotency_key,
                fingerprint=command_fingerprint(
                    scope, {**_fingerprint(choice), "party_id": str(party_id)}
                ),
            )
            if replay is None:
                revision = await record_choice(
                    session,
                    organization_id=org,
                    party_id=party_id,
                    category=choice.category,
                    channel=choice.channel,
                    opted_in=choice.opted_in,
                    consent_source=choice.consent_source,
                    evidence=choice.evidence,
                    principal_id=actor.principal_id,
                )
                await _audit(session, actor, party_id, choice, revision, idempotency_id)
                await complete_idempotency(session, idempotency_id, {"revision": revision})
            return await _party_preferences(session, org, party_id)


def _fingerprint(choice: PreferenceChoice) -> dict[str, object]:
    return {
        "category": choice.category,
        "channel": choice.channel,
        "opted_in": choice.opted_in,
        "consent_source": choice.consent_source,
        "evidence": choice.evidence,
    }


async def _audit(
    session: AsyncSession,
    actor: ActorContext,
    party_id: UUID,
    choice: PreferenceChoice,
    revision: int,
    idempotency_id: UUID,
) -> None:
    await append_audit(
        session,
        organization_id=actor.organization_id,
        principal_id=actor.principal_id,
        command_name="communications.set_preference",
        aggregate_kind="Party",
        aggregate_id=party_id,
        idempotency_id=idempotency_id,
        details={
            "category": choice.category,
            "channel": choice.channel,
            "opted_in": choice.opted_in,
            "revision": revision,
        },
    )


async def _sender_parties(
    session: AsyncSession, organization_id: UUID, sender: InboundContact
) -> list[UUID]:
    rows = (
        await session.execute(
            text(_SENDER_PARTIES + " ORDER BY cp.party_id"),
            {"org": organization_id, "channel": sender.channel, "value": sender.normalized_value},
        )
    ).all()
    return sorted({cast(UUID, row[0]) for row in rows})


async def _require_party(session: AsyncSession, organization_id: UUID, party_id: UUID) -> None:
    exists = (
        await session.execute(
            text(
                "SELECT EXISTS(SELECT 1 FROM request_engine.parties "
                "WHERE organization_id = :org AND id = :party AND active)"
            ),
            {"org": organization_id, "party": party_id},
        )
    ).scalar_one()
    if not exists:
        raise PreferenceSubjectNotFound("party_not_found")
