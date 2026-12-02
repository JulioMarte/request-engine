from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text

from request_engine.modules.queue.adapters.db.live_queue_history_reader import (
    read_staff_queue_history,
)
from request_engine.modules.queue.adapters.db.live_queue_mapping import staff_entry_from_row
from request_engine.modules.queue.adapters.db.turn_estimate_source import line_call_estimates
from request_engine.modules.queue.adapters.db.turn_order import load_turn_order, queue_service_day
from request_engine.modules.queue.adapters.db.turn_policy_store import load_turn_policy
from request_engine.modules.queue.application.turn_day_errors import QueueDayRangeInvalid
from request_engine.modules.queue.contracts.live_queue import (
    StaffQueueEntry,
    StaffQueueHistoryPage,
    WorkloadClassification,
)
from request_engine.modules.queue.domain.display import ticket_code
from request_engine.platform.db.session import SessionFactory, tenant_transaction


class PostgresLiveQueueReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def staff_queue(
        self,
        organization_id: UUID,
        queue_id: UUID,
        service_date: date | None = None,
    ) -> tuple[StaffQueueEntry, ...]:
        """Active turns of a queue's day: today by default, or a later day within the
        policy's ``advance_days`` (ADR 0030); a past day or one beyond it is
        ``QueueDayRangeInvalid``."""

        async with tenant_transaction(self._session_factory, organization_id) as session:
            visible = (
                await session.execute(
                    text(
                        "SELECT display_code FROM request_engine.service_queues "
                        "WHERE organization_id = :organization_id AND id = :queue_id"
                    ),
                    {"organization_id": organization_id, "queue_id": queue_id},
                )
            ).first()
            if visible is None:
                # Unknown or another tenant's queue: nothing to list, as before.
                return ()
            today = await queue_service_day(session, organization_id, queue_id)
            policy = (await load_turn_policy(session, organization_id, queue_id)).policy
            day = service_date or today
            if day < today:
                raise QueueDayRangeInvalid("past_day")
            if day > today + timedelta(days=policy.advance_days):
                raise QueueDayRangeInvalid("beyond_advance_days")
            rows = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT v.queue_entry_id, v.queue_id, v.subject_party_id,
                                   v.subject_display_name, v.reservation_id, v.status,
                                   v.scheduled_at, v.arrived_at, v.admitted_at, v.called_at,
                                   v.expected_workload_key, v.service_session_id,
                                   v.service_status, v.actual_resource_id,
                                   v.actual_location_id, v.actual_workload_key,
                                   v.service_started_at, v.service_completed_at,
                                   (
                                       v.status = 'waiting'
                                       AND h.id IS NULL
                                       AND s.id IS NULL
                                   ) AS recall_eligible,
                                   h.id AS recall_hold_id,
                                   h.condition_kind AS recall_hold_kind,
                                   h.until_at AS recall_hold_until_at,
                                   h.event_key AS recall_hold_event_key,
                                   h.reason AS recall_hold_reason,
                                   s.reason AS active_skip_reason,
                                   v.queue_revision, v.service_revision,
                                   qe.ticket_number, qe.service_date,
                                   qe.passed_while_remote_at, qe.joined_via,
                                   COALESCE(pr.priority, 'none') AS priority,
                                   pr.reason AS priority_reason,
                                   qe.queue_session_id,
                                   qs.display_name AS session_display_name
                              FROM request_read.live_service_staff_v1 v
                              JOIN request_engine.queue_entries qe
                                ON qe.organization_id = v.organization_id
                               AND qe.id = v.queue_entry_id
                              LEFT JOIN request_engine.queue_sessions qs
                                ON qs.organization_id = qe.organization_id
                               AND qs.id = qe.queue_session_id
                              LEFT JOIN LATERAL (
                                  SELECT id, condition_kind, until_at, event_key, reason
                                    FROM request_engine.queue_entry_recall_holds
                                   WHERE organization_id = v.organization_id
                                     AND queue_entry_id = v.queue_entry_id
                                     AND released_at IS NULL
                                     AND (
                                         condition_kind <> 'until_time'
                                         OR until_at > clock_timestamp()
                                     )
                                   ORDER BY created_at DESC, id DESC
                                   LIMIT 1
                              ) h ON TRUE
                              LEFT JOIN LATERAL (
                                  SELECT id, reason
                                    FROM request_engine.queue_entry_skips
                                   WHERE organization_id = v.organization_id
                                     AND queue_entry_id = v.queue_entry_id
                                     AND consumed_at IS NULL
                                   ORDER BY created_at DESC, id DESC
                                   LIMIT 1
                              ) s ON TRUE
                              LEFT JOIN LATERAL (
                                  SELECT priority, reason
                                    FROM request_engine.queue_entry_priorities
                                   WHERE organization_id = v.organization_id
                                     AND queue_entry_id = v.queue_entry_id
                                   ORDER BY created_at DESC, id DESC
                                   LIMIT 1
                              ) pr ON TRUE
                             WHERE v.organization_id = :organization_id
                               AND v.queue_id = :queue_id
                               AND v.queue_entry_id IS NOT NULL
                               AND v.status IN ('waiting','called','serving')
                               -- The day's turns (today by default, ADR 0030: a later day
                               -- by name); today a past day's serving visit stays visible
                               -- until staff finish it (the day close leaves it).
                               AND (
                                   qe.service_date = :service_date
                                   OR (v.status = 'serving' AND :is_today)
                               )
                             ORDER BY v.admitted_at, v.queue_entry_id
                            """
                        ),
                        {
                            "organization_id": organization_id,
                            "queue_id": queue_id,
                            "service_date": day,
                            "is_today": day == today,
                        },
                    )
                )
                .mappings()
                .all()
            )
            # F7g: the calling position of each waiting turn of that day, from the one
            # order definition (turn_order) that call_next uses.
            order = await load_turn_order(
                session,
                organization_id=organization_id,
                queue_id=queue_id,
                service_date=day,
                policy=policy,
            )
            # The likely call time of each waiting turn: the same estimator the patient
            # hears, so a later session («la tarde») never shows before it starts.
            estimates = await line_call_estimates(
                session,
                organization_id=organization_id,
                queue_id=queue_id,
                service_date=day,
                order=order,
                policy=policy,
            )
        positions = {turn.entry_id: turn.position for turn in order}
        display_code = cast(str | None, visible[0])
        return tuple(
            replace(
                entry,
                order_position=positions.get(entry.queue_entry_id),
                estimated_call_at=estimates.get(entry.queue_entry_id),
                ticket_code=(
                    ticket_code(display_code, entry.ticket_number)
                    if entry.ticket_number is not None
                    else None
                ),
            )
            for entry in (staff_entry_from_row(row) for row in rows)
        )

    async def staff_queue_history(
        self,
        organization_id: UUID,
        queue_id: UUID,
        *,
        window_start: datetime,
        window_end: datetime,
        limit: int,
        cursor: UUID | None,
    ) -> StaffQueueHistoryPage:
        return await read_staff_queue_history(
            self._session_factory,
            organization_id,
            queue_id,
            window_start=window_start,
            window_end=window_end,
            limit=limit,
            cursor=cursor,
        )

    async def workloads(
        self,
        organization_id: UUID,
    ) -> tuple[WorkloadClassification, ...]:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT id, workload_key, display_name, active, revision
                              FROM request_engine.operational_workload_classifications
                             WHERE organization_id = :organization_id AND active
                             ORDER BY workload_key, id
                            """
                        ),
                        {"organization_id": organization_id},
                    )
                )
                .mappings()
                .all()
            )
        return tuple(
            WorkloadClassification(
                id=cast(UUID, row["id"]),
                workload_key=cast(str, row["workload_key"]),
                display_name=cast(str, row["display_name"]),
                active=cast(bool, row["active"]),
                revision=cast(int, row["revision"]),
            )
            for row in rows
        )
