"""Owner dashboard read: transactional communications by purpose and outcome (E11).

Counts the tenant's CommunicationTasks whose scheduled send time
(``COALESCE(not_before, created_at)``) falls in ``[window_start, window_end)``, by
purpose, task status and the status of the task's latest delivery attempt
(``not_attempted`` when none exists). Notification-scheduler steps still planned (N1)
count as ``pending`` / ``not_attempted`` at their due instant. Contents, recipients and
render contexts are never returned.
"""

from collections import defaultdict
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text

from request_engine.modules.communications.application.queries.communication_summary import (
    PurposeSummary,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction


class PostgresCommunicationSummaryReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def summarize(
        self, organization_id: UUID, window_start: datetime, window_end: datetime
    ) -> tuple[PurposeSummary, ...]:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT purpose, task_status, delivery_status, count(*) AS n
                            FROM (
                            SELECT t.purpose, t.status AS task_status,
                                   COALESCE(latest.status, 'not_attempted') AS delivery_status
                            FROM request_engine.communication_tasks t
                            LEFT JOIN LATERAL (
                                SELECT d.status
                                FROM request_engine.communication_deliveries d
                                WHERE d.organization_id = t.organization_id
                                  AND d.communication_task_id = t.id
                                ORDER BY d.attempt_no DESC
                                LIMIT 1
                            ) latest ON true
                            WHERE t.organization_id = :organization_id
                              AND COALESCE(t.not_before, t.created_at) >= :window_start
                              AND COALESCE(t.not_before, t.created_at) < :window_end
                            UNION ALL
                            -- Scheduler steps not fired yet (N1): their task does not
                            -- exist until the step fires; they count as a pending,
                            -- not attempted send at their due instant (as the eager
                            -- appointment tasks did before).
                            SELECT s.purpose, 'pending', 'not_attempted'
                            FROM request_engine.notification_steps s
                            JOIN request_engine.notification_occurrences o
                              ON o.organization_id = s.organization_id
                             AND o.id = s.occurrence_id
                            WHERE s.organization_id = :organization_id
                              AND s.status = 'planned' AND o.status = 'active'
                              AND s.due_at >= :window_start AND s.due_at < :window_end
                            ) counted
                            GROUP BY 1, 2, 3
                            ORDER BY 1, 2, 3
                            """
                        ),
                        {
                            "organization_id": organization_id,
                            "window_start": window_start,
                            "window_end": window_end,
                        },
                    )
                )
                .mappings()
                .all()
            )
        summaries: dict[str, PurposeSummary] = {}
        task_counts: dict[str, defaultdict[str, int]] = {}
        delivery_counts: dict[str, defaultdict[str, int]] = {}
        for row in rows:
            purpose = cast(str, row["purpose"])
            count = int(row["n"])
            summary = summaries.setdefault(purpose, PurposeSummary(purpose=purpose))
            summary.total += count
            task_counts.setdefault(purpose, defaultdict(int))[cast(str, row["task_status"])] += (
                count
            )
            delivery_counts.setdefault(purpose, defaultdict(int))[
                cast(str, row["delivery_status"])
            ] += count
        for purpose, summary in summaries.items():
            summary.by_task_status = dict(task_counts[purpose])
            summary.by_delivery_status = dict(delivery_counts[purpose])
        return tuple(summaries[key] for key in sorted(summaries))
