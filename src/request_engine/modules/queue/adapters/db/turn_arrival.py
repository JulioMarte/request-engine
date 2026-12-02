"""A remote turn's physical arrival («ya llegué», or the front desk checking them in).

Arrival sets ``arrived_at`` once (the trigger freezes it), keeps the turn's place
(``admitted_at`` and number unchanged: with ``keep_place`` a turn passed while away is
first again) and marks the Reservation's attendance when the turn has one (B1).
Lock order: service queue -> entry -> reservation/attendance.
"""

from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.arrival_attendance import (
    record_reservation_arrival,
)
from request_engine.modules.queue.adapters.db.queue_entry_codec import (
    QUEUE_ENTRY_COLUMNS,
    queue_entry_from_json,
    queue_entry_from_row,
    queue_entry_to_json,
)
from request_engine.modules.queue.adapters.db.service_queue_commands import lock_active_queue
from request_engine.modules.queue.adapters.db.subject_authority import require_subject_authority
from request_engine.modules.queue.adapters.db.turn_order import queue_service_day
from request_engine.modules.queue.application.commands.arrive_turn import ArriveTurnCommand
from request_engine.modules.queue.application.errors import (
    QueueEntryNotArrivable,
    QueueEntryNotFound,
    QueueEntryRevisionConflict,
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

LIVE_ENTRY_COLUMNS = (
    "id,service_queue_id,subject_party_id,reservation_id,offering_id,status,"
    "arrived_at,admitted_at,called_at,expected_workload_classification_id,revision,"
    "ticket_number,service_date"
)


async def mark_turn_arrived(
    session: AsyncSession, organization_id: UUID, entry_id: UUID
) -> tuple[RowMapping, bool]:
    """Record the arrival of a locked remote entry; returns (live row, attendance marked)."""

    row = (
        (
            await session.execute(
                text(
                    f"""
                    UPDATE request_engine.queue_entries
                       SET arrived_at = clock_timestamp(), revision = revision + 1,
                           updated_at = clock_timestamp()
                     WHERE organization_id = :organization_id AND id = :entry_id
                       AND arrived_at IS NULL AND status IN ('waiting', 'called')
                    RETURNING {LIVE_ENTRY_COLUMNS}
                    """
                ),
                {"organization_id": organization_id, "entry_id": entry_id},
            )
        )
        .mappings()
        .one()
    )
    attendance = await record_reservation_arrival(
        session, organization_id, cast(UUID | None, row["reservation_id"])
    )
    await append_outbox(
        session,
        organization_id=organization_id,
        event_type="queue.entry_arrived.v1",
        aggregate_kind="QueueEntry",
        aggregate_id=entry_id,
        payload={
            "queue_entry_id": str(entry_id),
            "queue_id": str(row["service_queue_id"]),
            "subject_party_id": str(row["subject_party_id"]),
            "arrived_at": cast(datetime, row["arrived_at"]).isoformat(),
            "ticket_number": row["ticket_number"],
        },
    )
    return row, attendance


class PostgresTurnArrivalCommands:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def arrive_turn(self, command: ArriveTurnCommand) -> QueueEntry:
        fingerprint = command_fingerprint(
            "queue.arrive",
            {
                "queue_entry_id": command.queue_entry_id,
                "expected_revision": command.expected_revision,
            },
        )
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability="queue.arrive",
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return queue_entry_from_json(cast(dict[str, object], replay["entry"]))
            queue_id = (
                await session.execute(
                    text(
                        "SELECT service_queue_id FROM request_engine.queue_entries "
                        "WHERE organization_id = :organization_id AND id = :entry_id"
                    ),
                    {
                        "organization_id": command.organization_id,
                        "entry_id": command.queue_entry_id,
                    },
                )
            ).scalar_one_or_none()
            if queue_id is None:
                raise QueueEntryNotFound(None, command.queue_entry_id)
            await lock_active_queue(session, command.organization_id, cast(UUID, queue_id))
            current = (
                (
                    await session.execute(
                        text(
                            f"SELECT {QUEUE_ENTRY_COLUMNS} FROM request_engine.queue_entries "
                            "WHERE organization_id = :organization_id AND id = :entry_id "
                            "FOR UPDATE"
                        ),
                        {
                            "organization_id": command.organization_id,
                            "entry_id": command.queue_entry_id,
                        },
                    )
                )
                .mappings()
                .one()
            )
            authority = await require_subject_authority(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                subject_party_id=cast(UUID, current["subject_party_id"]),
                scope_key="queue.manage",
                allow_operator_override=command.allow_subject_override,
                inbound_contact=command.inbound_contact,
                queue_entry_id=command.queue_entry_id,
            )
            revision = int(current["revision"])
            if revision != command.expected_revision:
                raise QueueEntryRevisionConflict(
                    command.queue_entry_id, command.expected_revision, revision
                )
            today = await queue_service_day(session, command.organization_id, cast(UUID, queue_id))
            status = cast(str, current["status"])
            if status not in ("waiting", "called") or current["service_date"] != today:
                raise QueueEntryNotArrivable(command.queue_entry_id, status)
            attendance = False
            if current["arrived_at"] is None:
                live_row, attendance = await mark_turn_arrived(
                    session, command.organization_id, command.queue_entry_id
                )
                entry = queue_entry_from_row(live_row)
            else:
                entry = queue_entry_from_row(current)  # already present: nothing changes
            await append_audit(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                command_name="queue.arrive",
                aggregate_kind="QueueEntry",
                aggregate_id=command.queue_entry_id,
                idempotency_id=idempotency_id,
                details={
                    "queue_id": str(queue_id),
                    "already_present": current["arrived_at"] is not None,
                    "attendance_recorded": attendance,
                    "subject_authority": authority.audit_details(),
                },
            )
            await complete_idempotency(
                session, idempotency_id, {"entry": queue_entry_to_json(entry)}
            )
            return entry
