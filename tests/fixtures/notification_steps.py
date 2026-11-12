"""Read and fire notification-scheduler steps in PostgreSQL proofs (N1).

Since N1 an appointment reminder, attendance request, unanswered-attendance call or
follow-up recall is a planned ``notification_steps`` row until its moment; its
CommunicationTask is written when the step fires. Suites that used to read the eager
task right after booking read the planned step (``planned_steps``) or let the moment
arrive (``fire_steps``): SQL stands in for the clock and the claim loop only, the fire
handler and the due checks are the production ones (Booking's guards included).
"""

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

from psycopg import Connection

from request_engine.modules.booking.adapters.db.notice_reader import (
    PostgresAppointmentStepGuard,
    PostgresFollowUpRecallGuard,
)
from request_engine.modules.communications.adapters.db.appointment_due_checks import (
    FOLLOW_UP_SOURCE_KIND,
    RESERVATION_SOURCE_KIND,
    FollowUpStepDueCheck,
    ReservationStepDueCheck,
)
from request_engine.modules.communications.adapters.db.notification_scheduler import (
    NotificationStepFire,
)
from request_engine.modules.communications.adapters.db.preference_store import (
    PostgresPreferenceCheck,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.scheduling.postgres import ScheduledActionLease

PgConnection = Connection[Any]

STEP_COLUMNS = (
    "id",
    "purpose",
    "status",
    "skip_reason",
    "due_at",
    "fire_at",
    "expires_at",
    "task_dedupe_key",
    "render_extra",
    "channel",
    "source_id",
    "communication_task_id",
)


def planned_steps(
    conn: PgConnection,
    organization_id: UUID,
    source_id: object | None = None,
    purpose: str | None = None,
    *,
    statuses: Iterable[str] = ("planned",),
) -> list[dict[str, Any]]:
    """Steps of the tenant's ACTIVE occurrences (optionally one subject / purpose)."""

    rows = conn.execute(
        "SELECT s.id, s.purpose, s.status, s.skip_reason, s.due_at, s.fire_at, s.expires_at, "
        "s.task_dedupe_key, s.render_extra, s.channel, o.source_id, s.communication_task_id "
        "FROM request_engine.notification_steps s "
        "JOIN request_engine.notification_occurrences o "
        "ON o.organization_id = s.organization_id AND o.id = s.occurrence_id "
        "WHERE s.organization_id = %s AND s.status = ANY(%s) "
        "AND (%s::uuid IS NULL OR o.source_id = %s::uuid) "
        "AND (%s::text IS NULL OR s.purpose = %s::text) ORDER BY s.due_at, s.ordinal",
        (
            organization_id,
            list(statuses),
            None if source_id is None else str(source_id),
            None if source_id is None else str(source_id),
            purpose,
            purpose,
        ),
    ).fetchall()
    return [dict(zip(STEP_COLUMNS, row, strict=True)) for row in rows]


def production_step_fire(sessions: SessionFactory) -> NotificationStepFire:
    return NotificationStepFire(
        sessions,
        {
            RESERVATION_SOURCE_KIND: ReservationStepDueCheck(PostgresAppointmentStepGuard()),
            FOLLOW_UP_SOURCE_KIND: FollowUpStepDueCheck(PostgresFollowUpRecallGuard()),
        },
        preference_check=PostgresPreferenceCheck(),
    )


async def fire_steps(
    conn: PgConnection,
    sessions: SessionFactory,
    organization_id: UUID,
    source_id: object | None = None,
    purpose: str | None = None,
) -> int:
    """Let the planned steps' moments arrive and run their real fire handler.

    The steps' instants are moved to just now (the nominal instant recorded on the task
    as ``not_before`` is therefore "now"; suites that check the nominal instant read it
    from the planned step BEFORE firing).
    """

    steps = planned_steps(conn, organization_id, source_id, purpose)
    fire = production_step_fire(sessions)
    for step in steps:
        conn.execute(
            "UPDATE request_engine.notification_steps SET due_at = LEAST(due_at, "
            "clock_timestamp() - interval '1 second'), fire_at = NULL WHERE id = %s",
            (step["id"],),
        )
        claim = uuid4()
        row = conn.execute(
            "UPDATE request_engine.scheduled_actions SET status = 'leased', claim_token = %s, "
            "lease_until = clock_timestamp() + interval '5 minutes', attempt_count = 1 "
            "WHERE owner_module = 'communications' AND subject_kind = 'NotificationStep' "
            "AND subject_id = %s AND status = 'pending' RETURNING id, payload",
            (claim, step["id"]),
        ).fetchone()
        assert row is not None, "a planned step always has a pending fire action"
        await fire.handle(
            ScheduledActionLease(
                id=cast(UUID, row[0]),
                organization_id=organization_id,
                claim_token=claim,
                owner_module="communications",
                action_type="notification_step.fire",
                action_version=1,
                subject_kind="NotificationStep",
                subject_id=cast(UUID, step["id"]),
                payload=cast(dict[str, object], row[1]),
                attempt_count=1,
                lease_until=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        conn.execute(
            "UPDATE request_engine.scheduled_actions SET status = 'completed', "
            "claim_token = NULL, lease_until = NULL, completed_at = clock_timestamp() "
            "WHERE id = %s AND status = 'leased'",
            (row[0],),
        )
    return len(steps)
