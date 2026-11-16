"""Facts written for an admitted turn and for a refused remote request (ADR 0030).

* admitted: audit (``queue.join`` / ``queue.issue_turn``), the PII-free outbox fact
  ``queue.entry_joined.v1`` (now with ``queue_session_id``) and the idempotency receipt,
  in the admission's own transaction;
* refused: when a remote request is refused by a cap or by the day, the admission
  transaction rolled back; ``queue_turn_refusals`` records the refusal in a separate
  short transaction afterwards (no lock held, no contact data), once per (principal,
  idempotency key), so the owner metrics can say «12 people asked for another day».
"""

from datetime import date
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.queue_entry_codec import queue_entry_to_json
from request_engine.modules.queue.adapters.db.turn_admit import AdmittedTurn
from request_engine.modules.queue.adapters.db.turn_order import queue_service_day
from request_engine.modules.queue.application.errors import QueueTurnNotAdmissible
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import complete_idempotency
from request_engine.platform.outbox.postgres import append_outbox


async def record_turn_admitted(
    session: AsyncSession,
    *,
    organization_id: UUID,
    principal_id: UUID,
    idempotency_id: UUID,
    command_name: str,
    admitted: AdmittedTurn,
    presence: str,
    joined_via: str,
    reservation_id: UUID | None,
    audit_extra: dict[str, object],
) -> None:
    entry, plan = admitted.entry, admitted.plan
    session_id = str(plan.session_id) if plan.session_id is not None else None
    await append_audit(
        session,
        organization_id=organization_id,
        principal_id=principal_id,
        command_name=command_name,
        aggregate_kind="QueueEntry",
        aggregate_id=entry.id,
        idempotency_id=idempotency_id,
        details={
            "queue_id": str(entry.queue_id),
            "subject_party_id": str(entry.subject_party_id),
            "presence": presence,
            "joined_via": joined_via,
            "ticket_number": entry.ticket_number,
            "service_date": plan.service_date.isoformat(),
            "queue_session_id": session_id,
            "attendance_recorded": admitted.attendance_recorded,
            **audit_extra,
        },
    )
    await append_outbox(
        session,
        organization_id=organization_id,
        event_type="queue.entry_joined.v1",
        aggregate_kind="QueueEntry",
        aggregate_id=entry.id,
        payload={
            "queue_entry_id": str(entry.id),
            "queue_id": str(entry.queue_id),
            "subject_party_id": str(entry.subject_party_id),
            "reservation_id": str(reservation_id) if reservation_id else None,
            "admitted_at": entry.admitted_at.isoformat(),
            "service_date": plan.service_date.isoformat(),
            "queue_session_id": session_id,
            "ticket_number": entry.ticket_number,
            "presence": presence,
        },
    )
    await complete_idempotency(session, idempotency_id, {"entry": queue_entry_to_json(entry)})


async def record_turn_refusal(
    session_factory: SessionFactory,
    refused: QueueTurnNotAdmissible,
    *,
    organization_id: UUID,
    principal_id: UUID,
    idempotency_key: str,
    requested_date: date | None,
    requested_session_id: UUID | None,
    joined_via: str,
) -> None:
    if refused.reason not in QueueTurnNotAdmissible.COUNTED:
        return
    raw_date = refused.details.get("service_date")
    raw_session = refused.details.get("queue_session_id")
    async with tenant_transaction(session_factory, organization_id) as session:
        service_date = (
            date.fromisoformat(raw_date)
            if isinstance(raw_date, str)
            else requested_date
            or await queue_service_day(session, organization_id, refused.queue_id)
        )
        await session.execute(
            text(
                """
                INSERT INTO request_engine.queue_turn_refusals (
                    organization_id, service_queue_id, queue_session_id, requested_date,
                    reason, joined_via, principal_id, idempotency_key
                ) VALUES (
                    :organization_id, :queue_id, :session_id, :requested_date, :reason,
                    :joined_via, :principal_id, :idempotency_key
                )
                ON CONFLICT (organization_id, principal_id, idempotency_key) DO NOTHING
                """
            ),
            {
                "organization_id": organization_id,
                "queue_id": refused.queue_id,
                "session_id": (
                    UUID(raw_session) if isinstance(raw_session, str) else requested_session_id
                ),
                "requested_date": service_date,
                "reason": refused.reason,
                "joined_via": joined_via,
                "principal_id": principal_id,
                "idempotency_key": idempotency_key,
            },
        )
