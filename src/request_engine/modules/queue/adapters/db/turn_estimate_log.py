"""What the engine told each client, and how often it was right (migration 0028).

Advisory facts only: the log never feeds the order, the policy or any authority. It
answers two questions:

* «what did we last tell this turn?» - the baseline of ``queue_turn_window_changed``;
* «how often did the call fall inside the range we gave?» - coverage over the last 14
  days, from the last range told before each call. Below 70 % (with at least 20 calls)
  the estimator widens that queue's ranges by itself (design §3.3 «Honestidad»).
"""

from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.contracts.turns import TurnEstimate, TurnsAhead

TOLD_STATES = frozenset({"known", "cold_start", "doctor_not_started"})


async def log_estimate(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    queue_entry_id: UUID,
    ahead: TurnsAhead,
    estimate: TurnEstimate,
    issued_via: str,
) -> bool:
    """Append the range told to the client unless it repeats the last one told."""

    if (
        estimate.state not in TOLD_STATES
        or estimate.earliest_at is None
        or estimate.likely_at is None
        or estimate.latest_at is None
        or estimate.recommended_arrival_at is None
    ):
        return False
    inserted = (
        await session.execute(
            text(
                """
                INSERT INTO request_engine.queue_estimate_log (
                    organization_id, queue_entry_id, service_queue_id, issued_via, state,
                    basis, sample_count, ahead_total, ahead_on_site, ahead_remote,
                    earliest_at, likely_at, latest_at, recommended_arrival_at
                )
                SELECT :organization_id, :entry_id, :queue_id, :issued_via, :state, :basis,
                       :sample_count, :total, :on_site, :remote, :earliest, :likely, :latest,
                       :recommended
                 WHERE NOT EXISTS (
                     SELECT 1 FROM (
                         SELECT earliest_at, latest_at, recommended_arrival_at
                           FROM request_engine.queue_estimate_log
                          WHERE organization_id = :organization_id
                            AND queue_entry_id = :entry_id
                          ORDER BY issued_at DESC, id DESC LIMIT 1
                     ) last
                      WHERE last.earliest_at = :earliest AND last.latest_at = :latest
                        AND last.recommended_arrival_at = :recommended
                 )
                RETURNING id
                """
            ),
            {
                "organization_id": organization_id,
                "entry_id": queue_entry_id,
                "queue_id": queue_id,
                "issued_via": issued_via,
                "state": estimate.state,
                "basis": estimate.basis,
                "sample_count": estimate.sample_count,
                "total": ahead.total,
                "on_site": ahead.on_site,
                "remote": ahead.remote,
                "earliest": estimate.earliest_at,
                "likely": min(max(estimate.likely_at, estimate.earliest_at), estimate.latest_at),
                "latest": estimate.latest_at,
                "recommended": estimate.recommended_arrival_at,
            },
        )
    ).first()
    return inserted is not None


async def last_told_likely(
    session: AsyncSession, organization_id: UUID, queue_entry_id: UUID
) -> datetime | None:
    return cast(
        datetime | None,
        (
            await session.execute(
                text(
                    """
                    SELECT likely_at FROM request_engine.queue_estimate_log
                     WHERE organization_id = :organization_id AND queue_entry_id = :entry_id
                     ORDER BY issued_at DESC, id DESC LIMIT 1
                    """
                ),
                {"organization_id": organization_id, "entry_id": queue_entry_id},
            )
        ).scalar_one_or_none(),
    )


async def recent_coverage(
    session: AsyncSession, organization_id: UUID, queue_id: UUID
) -> tuple[int, float | None]:
    """(calls measured, share inside the last range told before the call), 14 days."""

    row = (
        await session.execute(
            text(
                """
                SELECT count(*) AS measured,
                       avg(CASE WHEN e.called_at BETWEEN told.earliest_at AND told.latest_at
                                THEN 1.0 ELSE 0.0 END) AS covered
                  FROM request_engine.queue_entries e
                  JOIN LATERAL (
                      SELECT l.earliest_at, l.latest_at
                        FROM request_engine.queue_estimate_log l
                       WHERE l.organization_id = e.organization_id
                         AND l.queue_entry_id = e.id AND l.issued_at <= e.called_at
                       ORDER BY l.issued_at DESC, l.id DESC LIMIT 1
                  ) told ON TRUE
                 WHERE e.organization_id = :organization_id AND e.service_queue_id = :queue_id
                   AND e.called_at >= clock_timestamp() - interval '14 days'
                """
            ),
            {"organization_id": organization_id, "queue_id": queue_id},
        )
    ).one()
    measured = int(row[0])
    return measured, (float(row[1]) if row[1] is not None else None)
