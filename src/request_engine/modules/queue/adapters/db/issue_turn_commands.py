"""``queue.issue_turn``: the desk gives a turn to a patient by their Party (F4, ADR 0030).

«Señora, le aparto el 12 del jueves»: a patient calls the office and the secretary gives
a turn, remote (today or a later day) or in the room (today). The authority is the
operator capability itself (like ``queue.check_in``); possessing a Party id is not
authority for anybody else. The capability is a low-impact write, so the assistant can do
it when the owner hands it on (assistant = employee); the patient-facing path stays
``queue_join`` with the sender's authority. The same day, session, cap and closed-day rules as a
remote ``queue_join`` apply, except the remote opening time (the desk answers the phone
when it is open) and the per-number cap (there is no sender number).
"""

from typing import cast

from request_engine.modules.queue.adapters.db.queue_entry_codec import queue_entry_from_json
from request_engine.modules.queue.adapters.db.queue_order_commands import insert_priority_fact
from request_engine.modules.queue.adapters.db.tenant_references import (
    require_active_subject_party,
)
from request_engine.modules.queue.adapters.db.turn_admit import TurnAdmission, admit_turn
from request_engine.modules.queue.adapters.db.turn_recording import (
    record_turn_admitted,
    record_turn_refusal,
)
from request_engine.modules.queue.application.commands.configure_sessions import IssueTurnCommand
from request_engine.modules.queue.application.errors import QueueTurnNotAdmissible
from request_engine.modules.queue.contracts.service_queue import QueueEntry
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import acquire_idempotency, command_fingerprint

_CAPABILITY = "queue.issue_turn"


class PostgresIssueTurnCommands:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def issue_turn(self, command: IssueTurnCommand) -> QueueEntry:
        fingerprint = command_fingerprint(
            _CAPABILITY,
            {
                "queue_id": command.queue_id,
                "subject_party_id": command.subject_party_id,
                "presence": command.presence,
                "service_date": command.service_date,
                "queue_session_id": command.queue_session_id,
                "priority": command.priority,
                "priority_reason": command.priority_reason,
            },
        )
        try:
            return await self._issue(command, fingerprint)
        except QueueTurnNotAdmissible as refused:
            await record_turn_refusal(
                self._session_factory,
                refused,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                idempotency_key=command.idempotency_key,
                requested_date=command.service_date,
                requested_session_id=command.queue_session_id,
                joined_via="staff",
            )
            raise

    async def _issue(self, command: IssueTurnCommand, fingerprint: str) -> QueueEntry:
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability=_CAPABILITY,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return queue_entry_from_json(cast(dict[str, object], replay["entry"]))
            await require_active_subject_party(
                session,
                organization_id=command.organization_id,
                subject_party_id=command.subject_party_id,
            )
            admitted = await admit_turn(
                session,
                TurnAdmission(
                    organization_id=command.organization_id,
                    queue_id=command.queue_id,
                    subject_party_id=command.subject_party_id,
                    presence=command.presence,
                    requested_date=command.service_date,
                    requested_session_id=command.queue_session_id,
                    joined_via="staff",
                    by_desk=True,
                ),
            )
            if command.priority is not None:
                await insert_priority_fact(
                    session,
                    organization_id=command.organization_id,
                    entry_id=admitted.entry.id,
                    principal_id=command.principal_id,
                    priority=command.priority,
                    reason=command.priority_reason,
                )
            await record_turn_admitted(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                idempotency_id=idempotency_id,
                command_name=_CAPABILITY,
                admitted=admitted,
                presence=command.presence,
                joined_via="staff",
                reservation_id=None,
                audit_extra={
                    "subject_authority": {"mode": "operator", "scope_key": "queue.issue_turn"},
                    "priority": command.priority,
                },
            )
            return admitted.entry
