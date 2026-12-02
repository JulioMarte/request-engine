from datetime import date
from typing import cast
from uuid import UUID

from sqlalchemy import text

from request_engine.modules.queue.adapters.db.subject_authority import require_subject_authority
from request_engine.modules.queue.adapters.db.turn_order import (
    entries_ahead as count_entries_ahead,
)
from request_engine.modules.queue.adapters.db.turn_policy_store import load_turn_policy
from request_engine.modules.queue.contracts.live_capacity import CustomerQueueProjectionTarget
from request_engine.platform.db.read_snapshot import postgres_snapshot_session
from request_engine.platform.db.read_snapshot_types import ReadSnapshot


async def read_customer_projection_target(
    snapshot: ReadSnapshot,
    *,
    organization_id: UUID,
    principal_id: UUID,
    queue_id: UUID,
    subject_party_id: UUID,
    allow_subject_override: bool,
) -> CustomerQueueProjectionTarget | None:
    session = postgres_snapshot_session(snapshot)
    await require_subject_authority(
        session,
        organization_id=organization_id,
        principal_id=principal_id,
        subject_party_id=subject_party_id,
        scope_key="queue.manage",
        allow_operator_override=allow_subject_override,
        lock_authority=False,
    )
    row = (
        (
            await session.execute(
                text(
                    """
                    SELECT id, admitted_at, status, service_date
                    FROM request_engine.queue_entries
                    WHERE organization_id = :organization_id
                      AND service_queue_id = :queue_id
                      AND subject_party_id = :subject_party_id
                      AND status IN ('waiting','called','serving')
                      AND service_date >= (
                          clock_timestamp() AT TIME ZONE
                          request_engine.service_queue_timezone(organization_id, :queue_id)
                      )::date
                    ORDER BY service_date, admitted_at, id
                    LIMIT 1
                    """
                ),
                {
                    "organization_id": organization_id,
                    "queue_id": queue_id,
                    "subject_party_id": subject_party_id,
                },
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    status = cast(str, row["status"])
    if status == "waiting":
        # The same «ahead» as queue.status and the client ticket (B2): turn_order.
        policy = (await load_turn_policy(session, organization_id, queue_id)).policy
        entries_ahead = (
            await count_entries_ahead(
                session,
                organization_id=organization_id,
                queue_id=queue_id,
                service_date=cast(date, row["service_date"]),
                entry_id=cast(UUID, row["id"]),
                policy=policy,
            )
        ).total
    else:
        entries_ahead = 0
    return CustomerQueueProjectionTarget(
        queue_entry_id=cast(UUID, row["id"]),
        entries_ahead=entries_ahead,
    )
