"""``queue.configure_policy``: replace a queue's turn policy (owner or delegated staff/bot).

Revision protocol: ``expected_revision = 0`` creates the first stored policy (until then
the owner defaults apply); afterwards it must equal the stored revision. One tenant
transaction: lock service queue -> lock policy row -> write -> audit -> idempotency.
"""

from dataclasses import replace
from datetime import time
from typing import cast
from uuid import UUID

from request_engine.modules.queue.adapters.db.service_queue_commands import lock_active_queue
from request_engine.modules.queue.adapters.db.turn_policy_store import (
    load_turn_policy,
    write_turn_policy,
)
from request_engine.modules.queue.application.commands.configure_turn_policy import (
    UpdateTurnPolicyCommand,
)
from request_engine.modules.queue.application.errors import QueuePolicyRevisionConflict
from request_engine.modules.queue.domain.turn_policy import (
    QueueTurnPolicy,
    StoredTurnPolicy,
    VisitorSlot,
)
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)


def _policy_json(policy: QueueTurnPolicy) -> dict[str, object]:
    return {
        "ordering": policy.ordering.value,
        "remote_tickets": policy.remote_tickets,
        "remote_open_at": policy.remote_open_at.isoformat() if policy.remote_open_at else None,
        "on_site_reserved_percent": policy.on_site_reserved_percent,
        "daily_cap": policy.daily_cap,
        "max_tickets_per_contact_per_day": policy.max_tickets_per_contact_per_day,
        "missed_turn": policy.missed_turn.value,
        "approaching_ahead_present": policy.approaching_ahead_present,
        "approaching_lead_minutes": policy.approaching_lead_minutes,
        "max_auto_notices_per_ticket": policy.max_auto_notices_per_ticket,
        "visitor_every_n_patients": policy.visitor_every_n_patients,
        "advance_days": policy.advance_days,
        "day_before_notice_at": (
            policy.day_before_notice_at.isoformat() if policy.day_before_notice_at else None
        ),
        "minutes_per_patient": policy.minutes_per_patient,
        "receives_visitors": policy.receives_visitors,
        "visitor_minutes": policy.visitor_minutes,
        "visitor_slot": policy.visitor_slot.value,
    }


class PostgresTurnPolicyCommands:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def read_policy(self, organization_id: UUID, queue_id: UUID) -> StoredTurnPolicy:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            await lock_active_queue(session, organization_id, queue_id)
            return await load_turn_policy(session, organization_id, queue_id)

    async def update_policy(self, command: UpdateTurnPolicyCommand) -> StoredTurnPolicy:
        fingerprint = command_fingerprint(
            "queue.configure_policy",
            {
                "queue_id": command.queue_id,
                "expected_revision": command.expected_revision,
                **{
                    key: value
                    for key, value in _policy_json(command.policy).items()
                    if key not in command.inherit
                },
                **({"inherit": sorted(command.inherit)} if command.inherit else {}),
            },
        )
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability="queue.configure_policy",
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                stored = cast(dict[str, object], replay.get("policy") or {})
                return StoredTurnPolicy(
                    policy=_with_inherited(command.policy, command.inherit, stored),
                    revision=cast(int, replay["revision"]),
                )
            await lock_active_queue(session, command.organization_id, command.queue_id)
            current = await load_turn_policy(
                session, command.organization_id, command.queue_id, lock=True
            )
            if current.revision != command.expected_revision:
                raise QueuePolicyRevisionConflict(
                    command.queue_id, command.expected_revision, current.revision
                )
            policy = replace(
                command.policy,
                **{name: getattr(current.policy, name) for name in command.inherit},
            )
            revision = await write_turn_policy(
                session,
                organization_id=command.organization_id,
                queue_id=command.queue_id,
                principal_id=command.principal_id,
                policy=policy,
                current_revision=current.revision,
            )
            await append_audit(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                command_name="queue.configure_policy",
                aggregate_kind="ServiceQueue",
                aggregate_id=command.queue_id,
                idempotency_id=idempotency_id,
                details={"policy": _policy_json(policy), "revision": revision},
            )
            await complete_idempotency(
                session, idempotency_id, {"revision": revision, "policy": _policy_json(policy)}
            )
            return StoredTurnPolicy(policy=policy, revision=revision)


def _with_inherited(
    policy: QueueTurnPolicy, inherit: frozenset[str], stored: dict[str, object]
) -> QueueTurnPolicy:
    """The replayed answer: inherited fields come from the stored receipt."""

    values: dict[str, object] = {}
    if "advance_days" in inherit and "advance_days" in stored:
        values["advance_days"] = int(cast(int, stored["advance_days"]))
    if "day_before_notice_at" in inherit and "day_before_notice_at" in stored:
        raw = stored["day_before_notice_at"]
        values["day_before_notice_at"] = time.fromisoformat(cast(str, raw)) if raw else None
    for name in ("minutes_per_patient", "visitor_minutes"):
        if name in inherit and name in stored:
            raw_minutes = stored[name]
            values[name] = int(cast(int, raw_minutes)) if raw_minutes is not None else None
    if "receives_visitors" in inherit and "receives_visitors" in stored:
        values["receives_visitors"] = bool(stored["receives_visitors"])
    if "visitor_slot" in inherit and "visitor_slot" in stored:
        values["visitor_slot"] = VisitorSlot(cast(str, stored["visitor_slot"]))
    return replace(policy, **values)  # type: ignore[arg-type]
