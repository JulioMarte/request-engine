"""Apply organization quiet hours to a task that is about to be sent.

Called by ``prepare_dispatch`` inside its task-locked transaction, right before a
SEND is prepared (first attempt, a retry or an escalation child alike), so every
delivery path respects the window. Deferral schedules one new ``dispatch_task`` at the
window end plus the task's deterministic anti-ban offset (``domain/send_spreading``)
under a deterministic dedupe key and records the decision on the task. A purpose whose
catalog behavior is ``expire`` is dropped instead: the task is cancelled with its pending
dispatch actions and never sent inside the window (audit 2026-12-01).
"""

from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.communications.adapters.db.dispatch_actions import (
    DISPATCH_ACTION_TYPE,
    DISPATCH_ACTION_VERSION,
)
from request_engine.modules.communications.adapters.db.quiet_hours_store import (
    current_quiet_hours,
)
from request_engine.modules.communications.contracts.patient_notices import (
    NOTICE_DROPPED_IN_QUIET_HOURS_EVENT,
)
from request_engine.modules.communications.domain.quiet_hours import (
    PATIENT_PURPOSES,
    QuietHoursDecision,
    QuietWindow,
    decide_quiet_hours,
    valid_timezone,
)
from request_engine.platform.outbox.postgres import append_outbox
from request_engine.platform.scheduling.store import schedule_action


async def defer_for_quiet_hours(
    session: AsyncSession,
    *,
    organization_id: UUID,
    task: RowMapping,
    db_now: datetime,
) -> QuietHoursDecision | None:
    """``DEFERRED`` when the send was moved to the end of the quiet window, ``EXPIRED``
    when it was dropped (task cancelled), None when the send goes ahead now."""

    purpose = cast(str, task["purpose"])
    if purpose not in PATIENT_PURPOSES:
        return None
    setting = await current_quiet_hours(session, organization_id)
    if not setting.enabled:
        return None
    render_context = cast(dict[str, object], task["render_context"])
    timezone = _timezone(render_context.get("timezone")) or _timezone(setting.timezone)
    if timezone is None:
        return None  # no known local clock for this patient: never guess one
    task_id = cast(UUID, task["id"])
    outcome = decide_quiet_hours(
        task_id=task_id,
        purpose=purpose,
        now=db_now,
        window=QuietWindow(setting.local_start, setting.local_end),
        timezone=timezone,
        expires_at=cast(datetime | None, task["expires_at"]),
        appointment_start=_instant(render_context.get("start_at")),
    )
    if outcome is None:
        return None
    await _record(session, organization_id, task_id, outcome.decision)
    if outcome.decision is QuietHoursDecision.KEPT_FOR_DEADLINE:
        return None
    if outcome.decision is QuietHoursDecision.EXPIRED:
        await _drop(session, organization_id, task_id)
        source_id = task["source_id"]
        await append_outbox(
            session,
            organization_id=organization_id,
            event_type=NOTICE_DROPPED_IN_QUIET_HOURS_EVENT,
            aggregate_kind="CommunicationTask",
            aggregate_id=task_id,
            payload={
                "communication_task_id": str(task_id),
                "purpose": purpose,
                "source_kind": task["source_kind"],
                "source_id": str(source_id) if source_id is not None else None,
            },
        )
        return QuietHoursDecision.EXPIRED
    await schedule_action(
        session,
        organization_id=organization_id,
        owner_module="communications",
        action_type=DISPATCH_ACTION_TYPE,
        action_version=DISPATCH_ACTION_VERSION,
        subject_kind="CommunicationTask",
        subject_id=task_id,
        dedupe_key=(
            f"communications:dispatch:{task_id}:quiet-hours:{outcome.window_end.isoformat()}:v1"
        ),
        execute_at=outcome.dispatch_at,
        payload={"communication_task_id": str(task_id)},
        max_attempts=8,
    )
    return QuietHoursDecision.DEFERRED


async def _drop(session: AsyncSession, organization_id: UUID, task_id: UUID) -> None:
    """Cancel the task and its pending dispatch work. Reached only with no delivery in
    flight (``prepare_dispatch`` returns a lookup or a completion before this rule)."""

    await session.execute(
        text(
            """
            UPDATE request_engine.communication_tasks
            SET status = 'cancelled', revision = revision + 1
            WHERE organization_id = :organization_id AND id = :task_id
              AND status IN ('pending', 'delivering')
            """
        ),
        {"organization_id": organization_id, "task_id": task_id},
    )
    await session.execute(
        text(
            """
            UPDATE request_engine.scheduled_actions
            SET status = 'cancelled', updated_at = clock_timestamp()
            WHERE organization_id = :organization_id
              AND owner_module = 'communications'
              AND subject_kind = 'CommunicationTask'
              AND subject_id = :task_id
              AND status = 'pending'
            """
        ),
        {"organization_id": organization_id, "task_id": task_id},
    )


async def _record(
    session: AsyncSession, organization_id: UUID, task_id: UUID, decision: QuietHoursDecision
) -> None:
    await session.execute(
        text(
            """
            UPDATE request_engine.communication_tasks
            SET quiet_hours_decision = :decision, revision = revision + 1
            WHERE organization_id = :organization_id AND id = :task_id
              AND quiet_hours_decision IS DISTINCT FROM :decision
            """
        ),
        {"organization_id": organization_id, "task_id": task_id, "decision": decision.value},
    )


def _timezone(value: object) -> str | None:
    return value if isinstance(value, str) and valid_timezone(value) else None


def _instant(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None
