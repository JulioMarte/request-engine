from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.day_close import close_past_service_days
from request_engine.modules.queue.adapters.db.queue_entry_codec import (
    QUEUE_ENTRY_COLUMNS,
    queue_entry_from_json,
    queue_entry_from_row,
    queue_entry_to_json,
)
from request_engine.modules.queue.adapters.db.queue_order_commands import insert_priority_fact
from request_engine.modules.queue.adapters.db.subject_authority import require_subject_authority
from request_engine.modules.queue.adapters.db.tenant_references import (
    require_active_subject_party,
    require_tenant_reference,
)
from request_engine.modules.queue.adapters.db.triage_selection import (
    consume_active_skips,
    lock_next_eligible_entry,
)
from request_engine.modules.queue.adapters.db.turn_admit import TurnAdmission, admit_turn
from request_engine.modules.queue.adapters.db.turn_order import queue_service_day
from request_engine.modules.queue.adapters.db.turn_recording import (
    record_turn_admitted,
    record_turn_refusal,
)
from request_engine.modules.queue.application.commands.call_next import CallNextCommand
from request_engine.modules.queue.application.commands.join_queue import JoinQueueCommand
from request_engine.modules.queue.application.errors import (
    QueueInactive,
    QueueNotFound,
    QueueTurnNotAdmissible,
)
from request_engine.modules.queue.contracts.service_queue import QueueEntry
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.outbox.postgres import append_outbox


class PostgresServiceQueueCommands:
    """Atomic PostgreSQL implementation of turn admission and calling."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def join_queue(self, command: JoinQueueCommand) -> QueueEntry:
        fingerprint = command_fingerprint(
            "queue.join",
            {
                "queue_id": command.queue_id,
                "subject_party_id": command.subject_party_id,
                "reservation_id": command.reservation_id,
                "offering_id": command.offering_id,
                "presence": command.presence,
                "service_date": command.service_date,
                "arrival_lead_minutes": command.arrival_lead_minutes,
                **(
                    {"priority": command.priority, "priority_reason": command.priority_reason}
                    if command.priority is not None
                    else {}
                ),
                # Only present when used, so earlier fingerprints stay valid (ADR 0030).
                **(
                    {"queue_session_id": command.queue_session_id}
                    if command.queue_session_id is not None
                    else {}
                ),
            },
        )
        try:
            return await self._join(command, fingerprint)
        except QueueTurnNotAdmissible as refused:
            await record_turn_refusal(
                self._session_factory,
                refused,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                idempotency_key=command.idempotency_key,
                requested_date=command.service_date,
                requested_session_id=command.queue_session_id,
                joined_via=command.joined_via,
            )
            raise

    async def _join(self, command: JoinQueueCommand, fingerprint: str) -> QueueEntry:
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idempotency_id, replay_data = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability="queue.join",
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay_data is not None:
                return queue_entry_from_json(cast(dict[str, object], replay_data["entry"]))

            await require_active_subject_party(
                session,
                organization_id=command.organization_id,
                subject_party_id=command.subject_party_id,
            )
            await require_tenant_reference(
                session,
                organization_id=command.organization_id,
                table_name="reservations",
                reference_kind="reservation_id",
                reference_id=command.reservation_id,
            )
            await require_tenant_reference(
                session,
                organization_id=command.organization_id,
                table_name="offerings",
                reference_kind="offering_id",
                reference_id=command.offering_id,
            )
            authority = await require_subject_authority(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                subject_party_id=command.subject_party_id,
                scope_key="queue.join",
                allow_operator_override=command.allow_subject_override,
                inbound_contact=command.inbound_contact,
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
                    joined_via=command.joined_via,
                    reservation_id=command.reservation_id,
                    offering_id=command.offering_id,
                    arrival_lead_minutes=command.arrival_lead_minutes,
                    contact_point_id=authority.contact_point_id,
                    sender=(
                        command.inbound_contact if authority.contact_point_id is not None else None
                    ),
                    appointment_must_be_today=command.inbound_contact is not None,
                ),
            )
            entry = admitted.entry
            if command.priority is not None:
                await insert_priority_fact(
                    session,
                    organization_id=command.organization_id,
                    entry_id=entry.id,
                    principal_id=command.principal_id,
                    priority=command.priority,
                    reason=command.priority_reason,
                )
            elif admitted.visitor_appointment:
                # An arrival with an appointment booked for a visitador médico (by staff).
                await insert_priority_fact(
                    session,
                    organization_id=command.organization_id,
                    entry_id=entry.id,
                    principal_id=command.principal_id,
                    priority="visitor",
                    reason=None,
                )
            await record_turn_admitted(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                idempotency_id=idempotency_id,
                command_name="queue.join",
                admitted=admitted,
                presence=command.presence,
                joined_via=command.joined_via,
                reservation_id=command.reservation_id,
                audit_extra={
                    "subject_authority": authority.audit_details(),
                    "priority": command.priority,
                },
            )
            return entry

    async def call_next(self, command: CallNextCommand) -> QueueEntry | None:
        fingerprint = command_fingerprint(
            "queue.call_next",
            {"queue_id": command.queue_id},
        )

        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idempotency_id, replay_data = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability="queue.call_next",
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay_data is not None:
                replay_entry = replay_data.get("entry")
                if replay_entry is None:
                    return None
                return queue_entry_from_json(cast(dict[str, object], replay_entry))

            await lock_active_queue(session, command.organization_id, command.queue_id)
            today = await queue_service_day(session, command.organization_id, command.queue_id)
            await close_past_service_days(session, command.organization_id, command.queue_id, today)
            entry_id = await lock_next_eligible_entry(
                session,
                command.organization_id,
                command.queue_id,
                stamp_passed=True,
            )
            if entry_id is None:
                await complete_idempotency(session, idempotency_id, {"entry": None})
                return None

            await consume_active_skips(
                session,
                command.organization_id,
                command.queue_id,
                entry_id,
            )
            row = (
                (
                    await session.execute(
                        text(
                            f"""
                            UPDATE request_engine.queue_entries
                               SET status = 'called',
                                   called_at = clock_timestamp(),
                                   revision = revision + 1
                             WHERE organization_id = :organization_id
                               AND id = :entry_id
                               AND status = 'waiting'
                            RETURNING {QUEUE_ENTRY_COLUMNS}
                            """
                        ),
                        {
                            "organization_id": command.organization_id,
                            "entry_id": entry_id,
                        },
                    )
                )
                .mappings()
                .one()
            )
            entry = queue_entry_from_row(row)

            await append_audit(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                command_name="queue.call_next",
                aggregate_kind="QueueEntry",
                aggregate_id=entry.id,
                idempotency_id=idempotency_id,
                details={"queue_id": str(command.queue_id), "ticket_number": entry.ticket_number},
            )
            await append_outbox(
                session,
                organization_id=command.organization_id,
                event_type="queue.entry_called.v1",
                aggregate_kind="QueueEntry",
                aggregate_id=entry.id,
                payload={
                    "queue_entry_id": str(entry.id),
                    "queue_id": str(entry.queue_id),
                    "subject_party_id": str(entry.subject_party_id),
                    "called_at": (entry.called_at.isoformat() if entry.called_at else None),
                    "service_date": today.isoformat(),
                    "ticket_number": entry.ticket_number,
                },
            )
            await complete_idempotency(
                session,
                idempotency_id,
                {"entry": queue_entry_to_json(entry)},
            )
            return entry


async def lock_active_queue(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    *,
    for_update: bool = True,
) -> None:
    row = (
        await session.execute(
            text(
                """
                SELECT active
                FROM request_engine.service_queues
                WHERE organization_id = :organization_id
                  AND id = :queue_id
                """
                + (" FOR UPDATE" if for_update else "")
            ),
            {"organization_id": organization_id, "queue_id": queue_id},
        )
    ).first()
    if row is None:
        raise QueueNotFound(queue_id)
    if row[0] is not True:
        raise QueueInactive(queue_id)
