from datetime import date, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.application.errors import AlreadyInQueue
from request_engine.modules.queue.application.live_commands import CheckInCommand


async def active_remote_turn_or_none(
    session: AsyncSession,
    command: CheckInCommand,
    service_date: date,
) -> UUID | None:
    """Today's active entry of the subject: a remote turn not yet arrived is returned (the
    front desk checks it in instead of creating a second turn); any other active entry
    is a conflict."""

    row = (
        await session.execute(
            text(
                "SELECT id, arrived_at, status FROM request_engine.queue_entries "
                "WHERE organization_id=:organization_id AND service_queue_id=:queue_id "
                "AND subject_party_id=:subject_party_id AND service_date=:service_date "
                "AND status IN ('waiting','called','serving') FOR UPDATE"
            ),
            {
                "organization_id": command.organization_id,
                "queue_id": command.queue_id,
                "subject_party_id": command.subject_party_id,
                "service_date": service_date,
            },
        )
    ).first()
    if row is None:
        return None
    if row[1] is None and row[2] in ("waiting", "called"):
        return cast(UUID, row[0])
    raise AlreadyInQueue(command.queue_id, command.subject_party_id)


async def insert_queue_entry(
    session: AsyncSession,
    command: CheckInCommand,
    offering_id: UUID | None,
    queue_session_id: UUID | None = None,
) -> RowMapping:
    raw_now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
    if not isinstance(raw_now, datetime):
        raise RuntimeError("PostgreSQL clock_timestamp() did not return datetime")
    return (
        (
            await session.execute(
                text(
                    "INSERT INTO request_engine.queue_entries "
                    "(organization_id,service_queue_id,subject_party_id,reservation_id,"
                    "offering_id,arrived_at,admitted_at,"
                    "expected_workload_classification_id,queue_session_id) VALUES "
                    "(:organization_id,:queue_id,:subject_party_id,:reservation_id,"
                    ":offering_id,:now,:now,:workload_id,:session_id) RETURNING "
                    "id,service_queue_id,subject_party_id,reservation_id,offering_id,status,"
                    "arrived_at,admitted_at,called_at,expected_workload_classification_id,revision,"
                    "ticket_number,service_date,queue_session_id"
                ),
                {
                    "organization_id": command.organization_id,
                    "queue_id": command.queue_id,
                    "subject_party_id": command.subject_party_id,
                    "reservation_id": command.reservation_id,
                    "offering_id": offering_id,
                    "now": raw_now,
                    "workload_id": command.expected_workload_classification_id,
                    "session_id": queue_session_id,
                },
            )
        )
        .mappings()
        .one()
    )
