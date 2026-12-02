"""Receivable commands: idempotent ingestion, staff settle, reminder policy and opt-out.

READ policy -> PLAN resolution/fingerprint -> LOCK receivable (FOR UPDATE; a first
concurrent insert of the same external_ref is decided by the unique key) -> VALIDATE ->
WRITE row + notice plan -> EMIT ScheduledActions, the withdraw outbox fact and audit, all
in one tenant transaction. No network I/O happens here.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.communications.contracts.communication_preferences import (
    CommunicationPreferences,
)
from request_engine.modules.communications.contracts.notification_programs import (
    NotificationScheduler,
)
from request_engine.modules.receivables.adapters.db.customer_resolution import (
    normalized_reference,
    resolve_customer,
)
from request_engine.modules.receivables.adapters.db.receivable_state import (
    load_receivable,
    read_policy_state,
    replan,
    withdraw_notices,
)
from request_engine.modules.receivables.application.commands import (
    Receivable,
    ReminderPolicyState,
    ReplaceReminderPolicyCommand,
    SetReminderOptOutCommand,
    SettleReceivableCommand,
    UpsertReceivableCommand,
    UpsertReceivableResult,
)
from request_engine.modules.receivables.application.errors import (
    ReceivableNotFound,
    ReceivablePartyNotFound,
    ReceivableRevisionConflict,
    ReceivableStateConflict,
    ReminderPolicyRevisionConflict,
)
from request_engine.modules.receivables.contracts.notices import RECEIVABLE_SOURCE_KIND
from request_engine.modules.receivables.domain.reminders import (
    ReceivableStatus,
    ReminderPolicy,
    normalize_domains,
    validate_amount,
    validate_concept,
    validate_currency,
    validate_external_ref,
    validate_payment_url,
)
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, actor_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.security.context import ActorContext

_LOCK = """
    SELECT id, revision, status, party_id, due_date, resolution, content_fingerprint
      FROM request_engine.receivables
     WHERE organization_id = :org AND {predicate}
     FOR UPDATE
"""


def _fingerprint(values: Mapping[str, object]) -> str:
    canonical = json.dumps(values, default=str, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


async def _locked(session: AsyncSession, org: UUID, **where: object) -> dict[str, Any] | None:
    predicate = " AND ".join(f"{key} = :{key}" for key in where)
    row = (
        (await session.execute(text(_LOCK.format(predicate=predicate)), {"org": org, **where}))
        .mappings()
        .first()
    )
    return None if row is None else dict(row)


class PostgresReceivableCommands:
    def __init__(
        self,
        session_factory: SessionFactory,
        scheduler: NotificationScheduler,
        preferences: CommunicationPreferences,
    ) -> None:
        self._session_factory = session_factory
        self._scheduler = scheduler
        self._preferences = preferences

    async def upsert(
        self, actor: ActorContext, command: UpsertReceivableCommand
    ) -> UpsertReceivableResult:
        org = actor.organization_id
        external_ref = validate_external_ref(command.external_ref)
        amount = validate_amount(command.amount)
        currency = validate_currency(command.currency)
        concept = validate_concept(command.concept)
        reference = normalized_reference(command.customer)
        request_fingerprint = command_fingerprint(
            "receivables.ingest",
            {
                "external_ref": external_ref,
                "customer": reference,
                "amount": str(amount),
                "currency": currency,
                "concept": concept,
                "due_date": command.due_date.isoformat(),
                "status": command.status.value,
                "payment_url": command.payment_url,
            },
        )
        async with actor_transaction(self._session_factory, actor) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                capability="receivables.ingest",
                idempotency_key=command.idempotency_key,
                fingerprint=request_fingerprint,
            )
            if replay is not None:
                replayed = await load_receivable(
                    session, org, UUID(str(replay["receivable_id"])), self._scheduler
                )
                assert replayed is not None
                return UpsertReceivableResult(receivable=replayed, created=False, changed=False)
            policy = await read_policy_state(session, org)
            payment_url = validate_payment_url(
                command.payment_url, policy.policy.allowed_payment_domains
            )
            party_id, resolution = await resolve_customer(session, org, reference)
            content = {
                "customer": reference,
                "amount": str(amount),
                "currency": currency,
                "concept": concept,
                "due_date": command.due_date.isoformat(),
                "status": command.status.value,
                "payment_url": payment_url,
                "party_id": party_id,
                "resolution": resolution.value,
            }
            fingerprint = _fingerprint(content)
            values = {
                "org": org,
                "external_ref": external_ref,
                "source": actor.principal_id,
                "party_id": party_id,
                "resolution": resolution.value,
                "reference": json.dumps(reference, sort_keys=True),
                "amount": amount,
                "currency": currency,
                "concept": concept,
                "due_date": command.due_date,
                "status": command.status.value,
                "payment_url": payment_url,
                "fingerprint": fingerprint,
            }
            current = await _locked(session, org, external_ref=external_ref)
            created = False
            if current is None:
                inserted = (
                    await session.execute(
                        text(
                            """
                            INSERT INTO request_engine.receivables (
                                organization_id, external_ref, source_principal_id, party_id,
                                resolution, customer_reference, amount, currency, concept,
                                due_date, status, status_source, payment_url,
                                content_fingerprint, settled_at
                            ) VALUES (
                                :org, :external_ref, :source, :party_id, :resolution,
                                CAST(:reference AS jsonb), :amount, :currency, :concept,
                                :due_date, :status, 'integration', :payment_url, :fingerprint,
                                CASE WHEN :status = 'pending' THEN NULL
                                     ELSE clock_timestamp() END
                            )
                            ON CONFLICT (organization_id, external_ref) DO NOTHING
                            RETURNING id
                            """
                        ),
                        values,
                    )
                ).scalar_one_or_none()
                if inserted is not None:
                    created = True
                    current = await _locked(session, org, id=inserted)
                else:
                    current = await _locked(session, org, external_ref=external_ref)
            assert current is not None
            changed = created
            if not created and current["content_fingerprint"] != fingerprint:
                changed = True
                await session.execute(
                    text(
                        """
                        UPDATE request_engine.receivables
                           SET source_principal_id = :source, party_id = :party_id,
                               resolution = :resolution,
                               customer_reference = CAST(:reference AS jsonb),
                               amount = :amount, currency = :currency, concept = :concept,
                               due_date = :due_date, status = :status,
                               status_source = 'integration', payment_url = :payment_url,
                               content_fingerprint = :fingerprint,
                               settled_at = CASE
                                   WHEN :status = 'pending' THEN NULL
                                   WHEN status = :status THEN settled_at
                                   ELSE clock_timestamp() END,
                               settled_by_principal_id = CASE
                                   WHEN :status = 'pending' THEN NULL
                                   WHEN status = :status THEN settled_by_principal_id
                                   ELSE :source END,
                               revision = revision + 1, updated_at = clock_timestamp()
                         WHERE organization_id = :org AND external_ref = :external_ref
                        """
                    ),
                    values,
                )
                current = await _locked(session, org, external_ref=external_ref)
                assert current is not None
            receivable_id = cast(UUID, current["id"])
            if changed:
                await replan(
                    session,
                    organization_id=org,
                    receivable=current,
                    policy=policy,
                    scheduler=self._scheduler,
                    preferences=self._preferences,
                )
                await append_audit(
                    session,
                    organization_id=org,
                    principal_id=actor.principal_id,
                    command_name="receivables.upsert",
                    aggregate_kind="Receivable",
                    aggregate_id=receivable_id,
                    idempotency_id=idempotency_id,
                    details={
                        "external_ref": external_ref,
                        "created": created,
                        "status": command.status.value,
                        "resolution": resolution.value,
                        "revision": int(current["revision"]),
                    },
                )
            await complete_idempotency(
                session, idempotency_id, {"receivable_id": str(receivable_id)}
            )
            view = await load_receivable(session, org, receivable_id, self._scheduler)
            assert view is not None
            return UpsertReceivableResult(receivable=view, created=created, changed=changed)

    async def settle(self, actor: ActorContext, command: SettleReceivableCommand) -> Receivable:
        if command.target_status is ReceivableStatus.PENDING:
            raise ValueError("a staff settlement is paid or cancelled")
        org = actor.organization_id
        capability = "receivables.manage"
        fingerprint = command_fingerprint(
            capability,
            {
                "receivable_id": command.receivable_id,
                "target_status": command.target_status.value,
                "expected_revision": command.expected_revision,
                "note": command.note,
            },
        )
        async with actor_transaction(self._session_factory, actor) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                capability=capability,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                view = await load_receivable(session, org, command.receivable_id, self._scheduler)
                if view is None:
                    raise ReceivableNotFound(command.receivable_id)
                return view
            current = await _locked(session, org, id=command.receivable_id)
            if current is None:
                raise ReceivableNotFound(command.receivable_id)
            if int(current["revision"]) != command.expected_revision:
                raise ReceivableRevisionConflict(command.receivable_id, int(current["revision"]))
            if current["status"] != ReceivableStatus.PENDING.value:
                raise ReceivableStateConflict(command.receivable_id, str(current["status"]))
            await session.execute(
                text(
                    """
                    UPDATE request_engine.receivables
                       SET status = :status, status_source = 'staff',
                           settled_at = clock_timestamp(), settled_by_principal_id = :actor,
                           revision = revision + 1, updated_at = clock_timestamp()
                     WHERE organization_id = :org AND id = :id
                    """
                ),
                {
                    "status": command.target_status.value,
                    "actor": actor.principal_id,
                    "org": org,
                    "id": command.receivable_id,
                },
            )
            current = await _locked(session, org, id=command.receivable_id)
            assert current is not None
            await replan(
                session,
                organization_id=org,
                receivable=current,
                policy=await read_policy_state(session, org),
                scheduler=self._scheduler,
                preferences=self._preferences,
            )
            await append_audit(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                command_name=f"receivables.mark_{command.target_status.value}",
                aggregate_kind="Receivable",
                aggregate_id=command.receivable_id,
                idempotency_id=idempotency_id,
                details={"note": command.note, "revision": int(current["revision"])},
            )
            await complete_idempotency(
                session, idempotency_id, {"receivable_id": str(command.receivable_id)}
            )
            view = await load_receivable(session, org, command.receivable_id, self._scheduler)
            assert view is not None
            return view

    async def replace_policy(
        self, actor: ActorContext, command: ReplaceReminderPolicyCommand
    ) -> ReminderPolicyState:
        policy = ReminderPolicy(
            enabled=command.enabled,
            days_before=command.days_before,
            on_due_date=command.on_due_date,
            overdue_every_days=command.overdue_every_days,
            overdue_max=command.overdue_max,
            send_local_time=command.send_local_time,
            timezone=command.timezone,
            allowed_payment_domains=normalize_domains(command.allowed_payment_domains),
        )
        org = actor.organization_id
        policy_fingerprint = command_fingerprint(
            "receivables.configure",
            {"policy": repr(policy), "expected_revision": command.expected_revision},
        )
        async with actor_transaction(self._session_factory, actor) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                capability="receivables.configure",
                idempotency_key=command.idempotency_key,
                fingerprint=policy_fingerprint,
            )
            if replay is not None:
                return await read_policy_state(session, org)
            current = (
                await session.execute(
                    text(
                        "SELECT revision FROM request_engine.receivable_reminder_policies "
                        "WHERE organization_id = :org FOR UPDATE"
                    ),
                    {"org": org},
                )
            ).scalar_one_or_none()
            current_revision = 0 if current is None else int(current)
            if current_revision != command.expected_revision:
                raise ReminderPolicyRevisionConflict(current_revision)
            await session.execute(
                text(
                    """
                    INSERT INTO request_engine.receivable_reminder_policies (
                        organization_id, enabled, days_before, on_due_date,
                        overdue_every_days, overdue_max, send_local_time, timezone,
                        allowed_payment_domains, updated_by_principal_id
                    ) VALUES (:org, :enabled, :days_before, :on_due_date, :every, :max,
                              :at, :timezone, CAST(:domains AS text[]), :actor)
                    ON CONFLICT (organization_id) DO UPDATE SET
                        enabled = EXCLUDED.enabled, days_before = EXCLUDED.days_before,
                        on_due_date = EXCLUDED.on_due_date,
                        overdue_every_days = EXCLUDED.overdue_every_days,
                        overdue_max = EXCLUDED.overdue_max,
                        send_local_time = EXCLUDED.send_local_time,
                        timezone = EXCLUDED.timezone,
                        allowed_payment_domains = EXCLUDED.allowed_payment_domains,
                        updated_by_principal_id = EXCLUDED.updated_by_principal_id,
                        revision = receivable_reminder_policies.revision + 1,
                        updated_at = clock_timestamp()
                    """
                ),
                {
                    "org": org,
                    "enabled": policy.enabled,
                    "days_before": policy.days_before,
                    "on_due_date": policy.on_due_date,
                    "every": policy.overdue_every_days,
                    "max": policy.overdue_max,
                    "at": policy.send_local_time,
                    "timezone": policy.timezone,
                    "domains": list(policy.allowed_payment_domains),
                    "actor": actor.principal_id,
                },
            )
            state = await read_policy_state(session, org)
            await append_audit(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                command_name="receivables.configure_reminders",
                aggregate_kind="Organization",
                aggregate_id=org,
                idempotency_id=idempotency_id,
                details={"revision": state.revision, "enabled": policy.enabled},
            )
            await complete_idempotency(session, idempotency_id, {"revision": state.revision})
            return state

    async def set_opt_out(self, actor: ActorContext, command: SetReminderOptOutCommand) -> bool:
        org = actor.organization_id
        capability = "receivables.manage"
        fingerprint = command_fingerprint(
            capability, {"party_id": command.party_id, "opted_out": command.opted_out}
        )
        async with actor_transaction(self._session_factory, actor) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                capability=capability,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return command.opted_out
            exists = (
                await session.execute(
                    text(
                        "SELECT EXISTS(SELECT 1 FROM request_engine.parties "
                        "WHERE organization_id = :org AND id = :party)"
                    ),
                    {"org": org, "party": command.party_id},
                )
            ).scalar_one()
            if not exists:
                raise ReceivablePartyNotFound(command.party_id)
            # N2: the opt-out is the person's billing preference in Communications
            # (category billing, every channel, consent source staff); the legacy
            # receivable_reminder_opt_outs rows are only read while no choice exists.
            await self._preferences.record_choice(
                session,
                organization_id=org,
                party_id=command.party_id,
                category="billing",
                channel="*",
                opted_in=not command.opted_out,
                consent_source="staff",
                evidence=None,
                principal_id=actor.principal_id,
            )
            await self._apply_opt_out(session, org, command)
            await append_audit(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                command_name="receivables.set_reminder_opt_out",
                aggregate_kind="Party",
                aggregate_id=command.party_id,
                idempotency_id=idempotency_id,
                details={"opted_out": command.opted_out},
            )
            await complete_idempotency(session, idempotency_id, {"opted_out": command.opted_out})
            return command.opted_out

    async def _apply_opt_out(
        self, session: AsyncSession, org: UUID, command: SetReminderOptOutCommand
    ) -> None:
        """Opting out stops every reminder ahead; opting back in re-plans the pending ones."""

        receivable_ids = [
            cast(UUID, row[0])
            for row in (
                await session.execute(
                    text(
                        """
                        SELECT id FROM request_engine.receivables
                         WHERE organization_id = :org AND party_id = :party
                           AND status = 'pending'
                         ORDER BY id FOR UPDATE
                        """
                    ),
                    {"org": org, "party": command.party_id},
                )
            ).all()
        ]
        policy = await read_policy_state(session, org)
        for receivable_id in receivable_ids:
            if command.opted_out:
                stopped = (
                    await session.execute(
                        text(
                            """
                            UPDATE request_engine.receivable_notices
                               SET status = CASE WHEN status = 'planned' THEN 'cancelled'
                                                 ELSE status END,
                                   updated_at = clock_timestamp()
                             WHERE organization_id = :org AND receivable_id = :id
                               AND status IN ('planned', 'created')
                            RETURNING id
                            """
                        ),
                        {"org": org, "id": receivable_id},
                    )
                ).all()
                await withdraw_notices(
                    session, org, receivable_id, [cast(UUID, row[0]) for row in stopped]
                )
                await self._scheduler.stop_occurrences(
                    session,
                    organization_id=org,
                    source_kind=RECEIVABLE_SOURCE_KIND,
                    source_id=receivable_id,
                    reason="opted_out",
                )
                continue
            await session.execute(
                text(
                    "UPDATE request_engine.receivables SET revision = revision + 1, "
                    "updated_at = clock_timestamp() WHERE organization_id = :org AND id = :id"
                ),
                {"org": org, "id": receivable_id},
            )
            current = await _locked(session, org, id=receivable_id)
            assert current is not None
            await replan(
                session,
                organization_id=org,
                receivable=current,
                policy=policy,
                scheduler=self._scheduler,
                preferences=self._preferences,
            )
