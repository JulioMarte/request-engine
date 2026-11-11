"""Read and replace a queue's stored turn policy (absent row = owner defaults)."""

from datetime import time
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.domain.turn_policy import (
    OWNER_DEFAULT_TURN_POLICY,
    MissedTurn,
    QueueTurnPolicy,
    StoredTurnPolicy,
    TurnOrdering,
)

_COLUMNS = (
    "ordering, remote_tickets, remote_open_at, on_site_reserved_percent, daily_cap, "
    "max_tickets_per_contact_per_day, missed_turn, approaching_ahead_present, "
    "approaching_lead_minutes, max_auto_notices_per_ticket, visitor_every_n_patients, revision"
)


def policy_from_row(row: RowMapping) -> QueueTurnPolicy:
    return QueueTurnPolicy(
        ordering=TurnOrdering(cast(str, row["ordering"])),
        remote_tickets=cast(bool, row["remote_tickets"]),
        remote_open_at=cast(time | None, row["remote_open_at"]),
        on_site_reserved_percent=int(row["on_site_reserved_percent"]),
        daily_cap=cast(int | None, row["daily_cap"]),
        max_tickets_per_contact_per_day=int(row["max_tickets_per_contact_per_day"]),
        missed_turn=MissedTurn(cast(str, row["missed_turn"])),
        approaching_ahead_present=int(row["approaching_ahead_present"]),
        approaching_lead_minutes=int(row["approaching_lead_minutes"]),
        max_auto_notices_per_ticket=int(row["max_auto_notices_per_ticket"]),
        visitor_every_n_patients=int(row["visitor_every_n_patients"]),
    )


async def load_turn_policy(
    session: AsyncSession, organization_id: UUID, queue_id: UUID, *, lock: bool = False
) -> StoredTurnPolicy:
    row = (
        (
            await session.execute(
                text(
                    f"SELECT {_COLUMNS} FROM request_engine.service_queue_policies "
                    "WHERE organization_id = :organization_id AND service_queue_id = :queue_id"
                    + (" FOR UPDATE" if lock else "")
                ),
                {"organization_id": organization_id, "queue_id": queue_id},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return StoredTurnPolicy(policy=OWNER_DEFAULT_TURN_POLICY, revision=0)
    return StoredTurnPolicy(policy=policy_from_row(row), revision=int(row["revision"]))


async def write_turn_policy(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    principal_id: UUID,
    policy: QueueTurnPolicy,
    current_revision: int,
) -> int:
    params: dict[str, object] = {
        "organization_id": organization_id,
        "queue_id": queue_id,
        "principal_id": principal_id,
        "ordering": policy.ordering.value,
        "remote_tickets": policy.remote_tickets,
        "remote_open_at": policy.remote_open_at,
        "reserved": policy.on_site_reserved_percent,
        "daily_cap": policy.daily_cap,
        "per_contact": policy.max_tickets_per_contact_per_day,
        "missed_turn": policy.missed_turn.value,
        "ahead_present": policy.approaching_ahead_present,
        "lead": policy.approaching_lead_minutes,
        "notices": policy.max_auto_notices_per_ticket,
        "visitor_every": policy.visitor_every_n_patients,
    }
    if current_revision == 0:
        statement = """
            INSERT INTO request_engine.service_queue_policies (
                organization_id, service_queue_id, ordering, remote_tickets, remote_open_at,
                on_site_reserved_percent, daily_cap, max_tickets_per_contact_per_day,
                missed_turn, approaching_ahead_present, approaching_lead_minutes,
                max_auto_notices_per_ticket, visitor_every_n_patients, updated_by_principal_id
            ) VALUES (
                :organization_id, :queue_id, :ordering, :remote_tickets, :remote_open_at,
                :reserved, :daily_cap, :per_contact, :missed_turn, :ahead_present, :lead,
                :notices, :visitor_every, :principal_id
            ) RETURNING revision
        """
    else:
        statement = """
            UPDATE request_engine.service_queue_policies
               SET ordering = :ordering, remote_tickets = :remote_tickets,
                   remote_open_at = :remote_open_at, on_site_reserved_percent = :reserved,
                   daily_cap = :daily_cap, max_tickets_per_contact_per_day = :per_contact,
                   missed_turn = :missed_turn, approaching_ahead_present = :ahead_present,
                   approaching_lead_minutes = :lead, max_auto_notices_per_ticket = :notices,
                   visitor_every_n_patients = :visitor_every,
                   updated_by_principal_id = :principal_id, revision = revision + 1
             WHERE organization_id = :organization_id AND service_queue_id = :queue_id
            RETURNING revision
        """
    return int((await session.execute(text(statement), params)).scalar_one())
