from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.turn_order import (
    queue_service_day,
    select_next_present_entry,
)
from request_engine.modules.queue.adapters.db.turn_policy_store import load_turn_policy


async def expire_queue_time_holds(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
) -> None:
    await session.execute(
        text(
            """
            UPDATE request_engine.queue_entry_recall_holds h
               SET released_at = clock_timestamp(), release_kind = 'expired'
             WHERE h.organization_id = :organization_id
               AND h.released_at IS NULL AND h.condition_kind = 'until_time'
               AND h.until_at <= clock_timestamp()
               AND EXISTS (
                   SELECT 1 FROM request_engine.queue_entries e
                    WHERE e.organization_id = h.organization_id
                      AND e.id = h.queue_entry_id
                      AND e.service_queue_id = :queue_id
               )
            """
        ),
        {"organization_id": organization_id, "queue_id": queue_id},
    )


async def lock_next_eligible_entry(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    *,
    stamp_passed: bool = False,
) -> UUID | None:
    """Lock today's next callable entry under the queue's turn order (``turn_order``).

    The caller holds the service-queue row lock. ``stamp_passed`` marks the remote turns
    the selection passes over (only ``call_next`` does it; the skip head check reads).
    """

    await expire_queue_time_holds(session, organization_id, queue_id)
    today = await queue_service_day(session, organization_id, queue_id)
    policy = (await load_turn_policy(session, organization_id, queue_id)).policy
    return await select_next_present_entry(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        service_date=today,
        policy=policy,
        stamp_passed=stamp_passed,
    )


async def consume_active_skips(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    selected_entry_id: UUID,
) -> None:
    await session.execute(
        text(
            """
            WITH consumed AS (
                UPDATE request_engine.queue_entry_skips s
                   SET consumed_at = clock_timestamp(),
                       consumed_by_entry_id = :selected_entry_id
                 WHERE s.organization_id = :organization_id
                   AND s.consumed_at IS NULL
                   AND EXISTS (
                       SELECT 1 FROM request_engine.queue_entries q
                        WHERE q.organization_id = s.organization_id
                          AND q.id = s.queue_entry_id
                          AND q.service_queue_id = :queue_id
                   )
                RETURNING queue_entry_id
            )
            UPDATE request_engine.queue_entries e
               SET revision = revision + 1
             WHERE e.organization_id = :organization_id AND e.status = 'waiting'
               AND e.id IN (SELECT queue_entry_id FROM consumed)
            """
        ),
        {
            "organization_id": organization_id,
            "queue_id": queue_id,
            "selected_entry_id": selected_entry_id,
        },
    )
