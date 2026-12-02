from typing import cast
from uuid import UUID

from request_engine.modules.queue.adapters.db.arrival_attendance import (
    record_reservation_arrival,
)
from request_engine.modules.queue.adapters.db.check_in_persistence import (
    active_remote_turn_or_none,
    insert_queue_entry,
)
from request_engine.modules.queue.adapters.db.day_close import close_past_service_days
from request_engine.modules.queue.adapters.db.intake_control_store import (
    require_queue_accepting_intake,
)
from request_engine.modules.queue.adapters.db.live_queue_locking import lock_active_queue
from request_engine.modules.queue.adapters.db.live_queue_recording import record_queue_fact
from request_engine.modules.queue.adapters.db.live_queue_serialization import (
    entry_from_json,
    entry_from_row,
    entry_to_json,
)
from request_engine.modules.queue.adapters.db.live_queue_validation import (
    MEDICAL_VISITOR_VISIT,
    ensure_reservation_not_served,
    require_active_subject,
    require_active_workload,
    require_offering,
    require_reservation_match,
)
from request_engine.modules.queue.adapters.db.queue_order_commands import insert_priority_fact
from request_engine.modules.queue.adapters.db.queue_session_store import load_sessions
from request_engine.modules.queue.adapters.db.turn_admission import queue_local_now
from request_engine.modules.queue.adapters.db.turn_arrival import mark_turn_arrived
from request_engine.modules.queue.adapters.db.turn_order import queue_service_day
from request_engine.modules.queue.application.errors import TenantReferenceNotUsable
from request_engine.modules.queue.application.live_commands import CheckInCommand
from request_engine.modules.queue.contracts.live_queue import LiveQueueEntry
from request_engine.modules.queue.domain.turn_sessions import session_for_arrival, sessions_on
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)


async def check_in(
    session_factory: SessionFactory,
    command: CheckInCommand,
) -> LiveQueueEntry:
    fingerprint = command_fingerprint(
        "queue.check_in",
        {
            "queue_id": command.queue_id,
            "subject_party_id": command.subject_party_id,
            "reservation_id": command.reservation_id,
            "offering_id": command.offering_id,
            "expected_workload_classification_id": (command.expected_workload_classification_id),
            # Only present when used, so earlier fingerprints stay valid across deploys.
            **(
                {"priority": command.priority, "priority_reason": command.priority_reason}
                if command.priority is not None
                else {}
            ),
        },
    )
    async with tenant_transaction(session_factory, command.organization_id) as session:
        idem, replay = await acquire_idempotency(
            session,
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            capability="queue.check_in",
            idempotency_key=command.idempotency_key,
            fingerprint=fingerprint,
        )
        if replay is not None:
            return entry_from_json(cast(dict[str, object], replay["entry"]))
        queue = await lock_active_queue(session, command.organization_id, command.queue_id)
        today = await queue_service_day(session, command.organization_id, command.queue_id)
        await close_past_service_days(session, command.organization_id, command.queue_id, today)
        visitor_appointment = False
        remote_entry_id = await active_remote_turn_or_none(session, command, today)
        if remote_entry_id is not None:
            # The client took a turn by WhatsApp and is now at the desk: same turn, now
            # present (its number and place are kept). Not a new admission, so a stopped
            # intake does not turn away somebody who already holds a turn.
            arrived_row, attendance = await mark_turn_arrived(
                session, command.organization_id, remote_entry_id
            )
            result = entry_from_row(arrived_row)
        else:
            # The intake-control row is locked in the same authoritative admission
            # transaction. A concurrent STOP_INTAKE therefore serializes with check-in:
            # either an admission commits before the stop, or the stop commits first
            # and this transaction fails closed without creating a QueueEntry.
            await require_queue_accepting_intake(
                session,
                organization_id=command.organization_id,
                service_queue_id=command.queue_id,
            )
            await require_active_subject(session, command.organization_id, command.subject_party_id)
            await require_active_workload(
                session,
                command.organization_id,
                command.expected_workload_classification_id,
            )
            offering_id = command.offering_id or cast(UUID | None, queue["offering_id"])
            if command.reservation_id is not None:
                # Lock order: service queue -> intake control -> reservation (FOR SHARE).
                # Booking cancel/reschedule lock the reservation FOR UPDATE and never a
                # service queue, so the edge is acyclic: a concurrent cancel either
                # commits first (the reservation is then no longer confirmed) or waits
                # until this admission commits. The appointment must be of today.
                match = await require_reservation_match(
                    session,
                    organization_id=command.organization_id,
                    queue_id=command.queue_id,
                    reservation_id=command.reservation_id,
                    subject_party_id=command.subject_party_id,
                    queue_location_id=cast(UUID | None, queue["location_id"]),
                    queue_offering_id=cast(UUID | None, queue["offering_id"]),
                    service_date=today,
                )
                await ensure_reservation_not_served(
                    session, command.organization_id, command.reservation_id
                )
                reservation_offering = match.offering_id
                visitor_appointment = match.visit_kind == MEDICAL_VISITOR_VISIT
                if offering_id is None:
                    offering_id = reservation_offering
                elif offering_id != reservation_offering:
                    raise TenantReferenceNotUsable("offering_id", offering_id)
            elif offering_id is not None:
                await require_offering(session, command.organization_id, offering_id)
            # ADR 0030: somebody in the room belongs to the session that already started.
            local_now, _ = await queue_local_now(session, command.organization_id, command.queue_id)
            arrival_session = session_for_arrival(
                sessions_on(
                    await load_sessions(session, command.organization_id, command.queue_id),
                    today,
                ),
                local_now.time(),
            )
            result = entry_from_row(
                await insert_queue_entry(
                    session,
                    command,
                    offering_id,
                    arrival_session.id if arrival_session is not None else None,
                )
            )
            attendance = await record_reservation_arrival(
                session, command.organization_id, command.reservation_id
            )
        if command.priority is not None:
            # F7g: the desk's priority for this admission, an ordinary order fact.
            await insert_priority_fact(
                session,
                organization_id=command.organization_id,
                entry_id=result.id,
                principal_id=command.principal_id,
                priority=command.priority,
                reason=command.priority_reason,
            )
        elif visitor_appointment:
            # The appointment was booked for a visitador médico: a visitor turn, ordered by
            # the doctor's rule (visitor_slot) and movable by the desk like any other.
            await insert_priority_fact(
                session,
                organization_id=command.organization_id,
                entry_id=result.id,
                principal_id=command.principal_id,
                priority="visitor",
                reason=None,
            )
        details: dict[str, object] = {
            "queue_id": str(command.queue_id),
            "subject_party_id": str(command.subject_party_id),
            "reservation_id": str(command.reservation_id) if command.reservation_id else None,
            "admission_kind": "reservation" if command.reservation_id else "walk_in",
            "remote_turn_arrived": remote_entry_id is not None,
            "attendance_recorded": attendance,
            "ticket_number": result.ticket_number,
            "priority": command.priority,
            "visitor_appointment": visitor_appointment,
        }
        await record_queue_fact(
            session,
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            idempotency_id=idem,
            command_name="queue.check_in",
            aggregate_id=result.id,
            event_type="queue.entry_checked_in.v1",
            details=details,
            payload={
                **details,
                "queue_entry_id": str(result.id),
                "arrived_at": result.arrived_at.isoformat() if result.arrived_at else None,
            },
        )
        await complete_idempotency(session, idem, {"entry": entry_to_json(result)})
        return result
