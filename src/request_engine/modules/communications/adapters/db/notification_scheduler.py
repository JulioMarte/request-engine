"""The one notification scheduler (N1): occurrences, steps and the step fire.

Contract: ``contracts/notification_programs.py``. ``open_occurrence``, ``stop_occurrences``
and ``planned_steps`` run inside the CALLER's transaction (the domain owner already holds
its root lock, e.g. the receivable row, or runs its own reconcile transaction);
``fire`` is the ScheduledAction handler.

Fire protocol (one Communications transaction, no provider I/O):

1. fence: ``lock_action_claim`` on the leased ScheduledAction;
2. read the step and its occurrence (no lock yet);
3. ask the owner ``SubjectDueCheck`` for the occurrence's ``source_kind`` (it locks the
   domain root, so a concurrent paid/cancel serializes here, in the same order as the
   domain's own stop: domain root -> step);
4. lock the step; still ``planned`` and occurrence ``active``, else no-op;
5. skip reasons in order: the owner's, ``window_closed``, ``channel_disabled`` (step
   pinned to a channel the business switched off), ``replied`` / ``nothing_to_answer``
   (``unless_replied``), the ``PreferenceCheck``, ``fatigue_limited`` (optional steps),
   then ``purpose_disabled`` / ``recipient_unavailable`` / ``dedupe_conflict``;
6. otherwise write the CommunicationTask and its first ``dispatch_task`` action (spread
   after now by the step's window, never reaching ``expires_at``), mark the step
   ``created`` and complete the occurrence when no planned step remains.

Quiet hours, the organization channel policy, escalation and fatigue on escalation
apply to that task unchanged at dispatch.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.communications.adapters.db.delivery_settings_store import (
    current_delivery_settings,
)
from request_engine.modules.communications.adapters.db.escalation_next_channel import (
    today_contact_count,
)
from request_engine.modules.communications.adapters.db.organization_channel_policy_reader import (
    notice_channel_policy,
)
from request_engine.modules.communications.adapters.db.task_store import (
    CommunicationTaskIntent,
    cancel_pending_tasks,
    insert_or_reuse_communication_task,
    validate_recipient_and_contact_point,
)
from request_engine.modules.communications.application.errors import (
    CommunicationDedupeConflict,
    RecipientNotFound,
)
from request_engine.modules.communications.contracts.notification_programs import (
    NOTIFICATION_STEP_ACTION,
    NOTIFICATION_STEP_ACTION_VERSION,
    OccurrenceRequest,
    PlannedNotificationStep,
    PreferenceCheck,
    ProgramInvalid,
    ProgramStep,
    SubjectDueCheck,
    step_from_data,
)
from request_engine.modules.communications.domain.errors import ChannelPurposeDisabled
from request_engine.modules.communications.domain.notification_program import (
    PlannedStep,
    expand_program,
    validate_program,
)
from request_engine.modules.communications.domain.purpose_catalog import PURPOSES_BY_KEY
from request_engine.modules.communications.domain.send_spreading import (
    spread_earlier,
    spread_later,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.scheduling.postgres import ScheduledActionLease
from request_engine.platform.scheduling.store import lock_action_claim, schedule_action
from request_engine.platform.worker.runtime import (
    LeaseLostWorkError,
    PermanentWorkError,
    RetryableWorkError,
)


class PostgresNotificationScheduler:
    """In-transaction scheduler surface (``NotificationScheduler``)."""

    async def open_occurrence(self, transaction: object, request: OccurrenceRequest) -> UUID:
        session = cast(AsyncSession, transaction)
        org = request.organization_id
        existing = (
            await session.execute(
                text(
                    """
                    SELECT id, generation, status
                      FROM request_engine.notification_occurrences
                     WHERE organization_id = :org AND source_kind = :kind
                       AND source_id = :source AND program_key = :program
                       AND (status IN ('active', 'completed') OR generation = :generation)
                     ORDER BY id FOR UPDATE
                    """
                ),
                {
                    "org": org,
                    "kind": request.source_kind,
                    "source": request.source_id,
                    "program": request.program_key,
                    "generation": request.generation,
                },
            )
        ).all()
        for row in existing:
            if row[1] == request.generation:
                return cast(UUID, row[0])  # same generation: idempotent replay
        # Older generations (still active, or completed with a task still pending) stop:
        # their planned steps and pending tasks no longer describe the subject.
        await _stop(session, org, [cast(UUID, row[0]) for row in existing], "superseded")
        steps, enabled = await _resolve_program(session, org, request)
        db_now = await _now(session)
        occurrence_id = await _insert_occurrence(session, request, steps, enabled)
        if not enabled:
            return occurrence_id
        planned = expand_program(
            steps, anchor_at=request.anchor_at, timezone=request.timezone, now=db_now
        )
        for item in planned:
            await _plan_step(session, org, occurrence_id, item, db_now)
        if not planned:
            await _set_occurrence(session, org, occurrence_id, "completed", None)
        return occurrence_id

    async def stop_occurrences(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        source_kind: str,
        source_id: UUID,
        reason: str,
    ) -> int:
        session = cast(AsyncSession, transaction)
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id FROM request_engine.notification_occurrences
                     WHERE organization_id = :org AND source_kind = :kind
                       AND source_id = :source AND status IN ('active', 'completed')
                     ORDER BY id FOR UPDATE
                    """
                ),
                {"org": organization_id, "kind": source_kind, "source": source_id},
            )
        ).all()
        return await _stop(session, organization_id, [cast(UUID, row[0]) for row in rows], reason)

    async def planned_steps(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        source_kind: str,
        source_ids: tuple[UUID, ...],
    ) -> dict[UUID, tuple[PlannedNotificationStep, ...]]:
        if not source_ids:
            return {}
        session = cast(AsyncSession, transaction)
        rows = (
            await session.execute(
                text(
                    """
                    SELECT o.source_id, s.purpose, s.due_at
                      FROM request_engine.notification_steps s
                      JOIN request_engine.notification_occurrences o
                        ON o.organization_id = s.organization_id AND o.id = s.occurrence_id
                     WHERE s.organization_id = :org AND o.source_kind = :kind
                       AND o.source_id = ANY(CAST(:ids AS uuid[]))
                       AND o.status = 'active' AND s.status = 'planned'
                     ORDER BY s.due_at, s.ordinal
                    """
                ),
                {
                    "org": organization_id,
                    "kind": source_kind,
                    "ids": [str(value) for value in source_ids],
                },
            )
        ).all()
        result: dict[UUID, list[PlannedNotificationStep]] = {}
        for source, purpose, due_at in rows:
            result.setdefault(cast(UUID, source), []).append(
                PlannedNotificationStep(purpose=str(purpose), due_at=cast(datetime, due_at))
            )
        return {key: tuple(value) for key, value in result.items()}


async def _insert_occurrence(
    session: AsyncSession,
    request: OccurrenceRequest,
    steps: tuple[ProgramStep, ...],
    enabled: bool,
) -> UUID:
    return cast(
        UUID,
        (
            await session.execute(
                text(
                    """
                    INSERT INTO request_engine.notification_occurrences (
                        organization_id, program_key, source_kind, source_id,
                        generation, anchor_at, timezone, recipient_party_id,
                        task_source_kind, task_dedupe_prefix, render_context, program,
                        status, stop_reason, task_source_id, task_not_before,
                        channel_policy, sender_hint
                    ) VALUES (
                        :org, :program, :kind, :source, :generation, :anchor, :tz,
                        :recipient, :task_kind, :prefix, CAST(:context AS jsonb),
                        CAST(:steps AS jsonb), :status, :stop_reason, :task_source,
                        :task_not_before, CAST(:channel_policy AS jsonb), :sender_hint
                    ) RETURNING id
                    """
                ),
                {
                    "org": request.organization_id,
                    "program": request.program_key,
                    "kind": request.source_kind,
                    "source": request.source_id,
                    "generation": request.generation,
                    "anchor": request.anchor_at,
                    "tz": request.timezone,
                    "recipient": request.recipient_party_id,
                    "task_kind": request.task_source_kind,
                    "prefix": request.task_dedupe_prefix,
                    "context": json.dumps(request.render_context, default=str),
                    "steps": json.dumps([step.as_data() for step in steps]),
                    "status": "active" if enabled else "stopped",
                    "stop_reason": None if enabled else "program_disabled",
                    "task_source": request.task_source_id,
                    "task_not_before": request.task_not_before,
                    "sender_hint": request.sender_hint,
                    "channel_policy": (
                        json.dumps(request.channel_policy)
                        if request.channel_policy is not None
                        else None
                    ),
                },
            )
        ).scalar_one(),
    )


async def _plan_step(
    session: AsyncSession, org: UUID, occurrence_id: UUID, item: PlannedStep, db_now: datetime
) -> None:
    step = item.step
    step_id = cast(
        UUID,
        (
            await session.execute(
                text(
                    """
                    INSERT INTO request_engine.notification_steps (
                        organization_id, occurrence_id, ordinal, purpose,
                        template_key, due_at, expires_at, optional,
                        dispatch_spread_seconds, task_dedupe_key, render_extra, channel,
                        unless_replied
                    ) VALUES (
                        :org, :occurrence, :ordinal, :purpose, :template, :due,
                        :expires, :optional, :spread, :dedupe, CAST(:extra AS jsonb),
                        :channel, :unless_replied
                    ) RETURNING id
                    """
                ),
                {
                    "org": org,
                    "occurrence": occurrence_id,
                    "ordinal": item.ordinal,
                    "purpose": step.purpose,
                    "template": step.template_key or step.purpose,
                    "due": item.due_at,
                    "expires": item.expires_at,
                    "optional": step.optional,
                    "spread": int(step.dispatch_spread.total_seconds()),
                    "dedupe": step.dedupe_key,
                    "extra": json.dumps(step.render_extra),
                    "channel": step.channel,
                    "unless_replied": step.unless_replied,
                },
            )
        ).scalar_one(),
    )
    # Early spread (anti-ban, deterministic per step): fire up to ``early_spread`` before
    # the due instant, never before now and never later than due.
    fire_at = spread_earlier(item.due_at, step_id, step.early_spread, not_before=db_now)
    if fire_at != item.due_at:
        await session.execute(
            text(
                "UPDATE request_engine.notification_steps SET fire_at = :fire "
                "WHERE organization_id = :org AND id = :id"
            ),
            {"fire": fire_at, "org": org, "id": step_id},
        )
    await schedule_action(
        session,
        organization_id=org,
        owner_module="communications",
        action_type=NOTIFICATION_STEP_ACTION,
        action_version=NOTIFICATION_STEP_ACTION_VERSION,
        subject_kind="NotificationStep",
        subject_id=step_id,
        dedupe_key=f"communications:notification-step:{step_id}:v1",
        execute_at=fire_at,
        payload={"step_id": str(step_id)},
    )


async def _resolve_program(
    session: AsyncSession, org: UUID, request: OccurrenceRequest
) -> tuple[tuple[ProgramStep, ...], bool]:
    """The business's stored program for the key wins over the domain default steps."""

    row = (
        (
            await session.execute(
                text(
                    "SELECT enabled, steps FROM request_engine.notification_programs "
                    "WHERE organization_id = :org AND program_key = :program"
                ),
                {"org": org, "program": request.program_key},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return validate_program(request.steps), True
    raw = cast(list[object], row["steps"])
    stored = tuple(step_from_data(cast(dict[str, object], item)) for item in raw)
    return validate_program(stored), bool(row["enabled"])


async def _stop(session: AsyncSession, org: UUID, occurrence_ids: list[UUID], reason: str) -> int:
    """Stop occurrences (already locked): planned steps and pending tasks are cancelled."""

    if not occurrence_ids:
        return 0
    ids = [str(value) for value in occurrence_ids]
    planned = (
        await session.execute(
            text(
                """
                UPDATE request_engine.notification_steps
                   SET status = 'cancelled', updated_at = clock_timestamp()
                 WHERE organization_id = :org AND occurrence_id = ANY(CAST(:ids AS uuid[]))
                   AND status = 'planned'
                RETURNING id
                """
            ),
            {"org": org, "ids": ids},
        )
    ).all()
    if planned:
        await session.execute(
            text(
                """
                UPDATE request_engine.scheduled_actions
                   SET status = 'cancelled', updated_at = clock_timestamp()
                 WHERE organization_id = :org AND owner_module = 'communications'
                   AND subject_kind = 'NotificationStep'
                   AND subject_id = ANY(CAST(:steps AS uuid[])) AND status = 'pending'
                """
            ),
            {"org": org, "steps": [str(row[0]) for row in planned]},
        )
    tasks = (
        await session.execute(
            text(
                """
                SELECT t.id FROM request_engine.communication_tasks t
                  JOIN request_engine.notification_steps s
                    ON s.organization_id = t.organization_id AND s.communication_task_id = t.id
                 WHERE s.organization_id = :org AND s.occurrence_id = ANY(CAST(:ids AS uuid[]))
                   AND t.status = 'pending'
                 ORDER BY t.id FOR UPDATE OF t
                """
            ),
            {"org": org, "ids": ids},
        )
    ).all()
    task_ids = tuple(cast(UUID, row[0]) for row in tasks)
    await cancel_pending_tasks(session, org, task_ids)
    await session.execute(
        text(
            """
            UPDATE request_engine.notification_occurrences
               SET status = 'stopped', stop_reason = :reason, updated_at = clock_timestamp()
             WHERE organization_id = :org AND id = ANY(CAST(:ids AS uuid[]))
               AND status <> 'stopped'
            """
        ),
        {"org": org, "ids": ids, "reason": reason},
    )
    return len(planned) + len(task_ids)


async def _set_occurrence(
    session: AsyncSession, org: UUID, occurrence_id: UUID, status: str, reason: str | None
) -> None:
    await session.execute(
        text(
            "UPDATE request_engine.notification_occurrences SET status = :status, "
            "stop_reason = :reason, updated_at = clock_timestamp() "
            "WHERE organization_id = :org AND id = :id AND status = 'active'"
        ),
        {"org": org, "id": occurrence_id, "status": status, "reason": reason},
    )


async def _now(session: AsyncSession) -> datetime:
    return cast(datetime, (await session.execute(text("SELECT clock_timestamp()"))).scalar_one())


class NotificationStepFire:
    """ScheduledAction ``communications/notification_step.fire`` v1."""

    def __init__(
        self,
        session_factory: SessionFactory,
        due_checks: Mapping[str, SubjectDueCheck],
        preference_check: PreferenceCheck | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._due_checks = dict(due_checks)
        self._preferences = preference_check

    async def handle(self, lease: ScheduledActionLease) -> None:
        if (
            lease.owner_module != "communications"
            or lease.action_type != NOTIFICATION_STEP_ACTION
            or lease.action_version != NOTIFICATION_STEP_ACTION_VERSION
        ):
            raise PermanentWorkError("unsupported_notification_step_action")
        raw = lease.payload.get("step_id")
        try:
            step_id = UUID(str(raw))
        except ValueError as exc:
            raise PermanentWorkError("notification_step_payload_invalid") from exc
        org = lease.organization_id
        async with tenant_transaction(self._session_factory, org) as session:
            if not await lock_action_claim(
                session, action_id=lease.id, claim_token=lease.claim_token
            ):
                raise LeaseLostWorkError("notification_step_fence_lost")
            await self._fire(session, org, step_id)

    async def _fire(self, session: AsyncSession, org: UUID, step_id: UUID) -> None:
        row = await _step_row(session, org, step_id, lock=False)
        if row is None or row["status"] != "planned":
            return
        db_now = await _now(session)
        if cast(datetime, row["fire_at"] or row["due_at"]) > db_now:
            raise RetryableWorkError("notification_step_claimed_early")
        check = self._due_checks.get(str(row["source_kind"]))
        if check is None:
            raise PermanentWorkError(f"no due check for {row['source_kind']}")
        verdict = await check.still_due(
            session,
            organization_id=org,
            source_id=cast(UUID, row["source_id"]),
            generation=str(row["generation"]),
            purpose=str(row["purpose"]),
        )
        row = await _step_row(session, org, step_id, lock=True)
        if row is None or row["status"] != "planned":
            return
        if row["occurrence_status"] != "active":
            await _mark_step(session, org, step_id, "cancelled", None, None)
            return
        reason = verdict.skip_reason or await self._refusal(session, org, row, db_now)
        task_id: UUID | None = None
        if reason is None:
            task_id, reason = await _write_task(
                session, org, row, verdict.render_context, db_now, step_id
            )
        if task_id is None:
            await _mark_step(session, org, step_id, "skipped", reason or "not_deliverable", None)
        else:
            await _mark_step(session, org, step_id, "created", None, task_id)
        await _complete_if_done(session, org, cast(UUID, row["occurrence_id"]))

    async def _refusal(
        self, session: AsyncSession, org: UUID, row: RowMapping, db_now: datetime
    ) -> str | None:
        """Communications' own skip reasons after the owner said «still due»."""

        expires_at = cast(datetime | None, row["expires_at"])
        if expires_at is not None and expires_at <= db_now:
            return "window_closed"
        channel = cast(str | None, row["channel"])
        if channel is not None:
            settings = await current_delivery_settings(session, org)
            if not settings.settings.channel_enabled(channel):
                return "channel_disabled"
        if row["unless_replied"]:
            replied, handed_over = await _earlier_answer_state(session, org, row)
            if replied:
                return "replied"
            if not handed_over:
                return "nothing_to_answer"
        recipient = cast(UUID, row["recipient_party_id"])
        if self._preferences is not None:
            refusal = await self._preferences.refusal(
                session, organization_id=org, recipient_party_id=recipient, purpose=row["purpose"]
            )
            if refusal is not None:
                return refusal
        if row["optional"]:
            return await _daily_cap_refusal(session, org, recipient, str(row["purpose"]))
        return None


async def _daily_cap_refusal(
    session: AsyncSession, org: UUID, recipient: UUID, purpose: str
) -> str | None:
    """The global daily cap per person across every purpose (N2), for OPTIONAL steps.

    ``n`` = tasks already written today for the person (every program and purpose, the
    escalation fatigue definition); ``h`` = planned steps still due today for the person
    whose purpose is MORE urgent (lower catalog priority number): they keep their room.
    The optional step yields (``fatigue_limited``) when ``n + h`` reaches the business's
    ``daily_cap_per_person`` (default 5). Mandatory steps are never held back.
    """

    settings = await current_delivery_settings(session, org)
    spec = PURPOSES_BY_KEY.get(purpose)
    priority = spec.priority if spec is not None else 100
    more_urgent = [key for key, item in PURPOSES_BY_KEY.items() if item.priority < priority]
    contacts = await today_contact_count(session, organization_id=org, recipient_party_id=recipient)
    ahead = (
        await session.execute(
            text(
                """
                SELECT count(*) FROM request_engine.notification_steps s
                  JOIN request_engine.notification_occurrences o
                    ON o.organization_id = s.organization_id AND o.id = s.occurrence_id
                 WHERE s.organization_id = :org AND o.recipient_party_id = :recipient
                   AND o.status = 'active' AND s.status = 'planned'
                   AND s.due_at >= clock_timestamp()
                   AND s.due_at < CAST(clock_timestamp()::date + 1 AS timestamptz)
                   AND s.purpose = ANY(CAST(:purposes AS text[]))
                """
            ),
            {"org": org, "recipient": recipient, "purposes": more_urgent},
        )
    ).scalar_one()
    if contacts + int(ahead) >= settings.settings.daily_cap_per_person:
        return "fatigue_limited"
    return None


async def _earlier_answer_state(
    session: AsyncSession, org: UUID, row: RowMapping
) -> tuple[bool, bool]:
    """(the recipient replied to a delivery of an earlier step of this occurrence, some
    earlier step's task was handed to a provider: accepted or delivered)."""

    result = (
        await session.execute(
            text(
                """
                SELECT
                  EXISTS (
                    SELECT 1 FROM request_engine.notification_steps s
                      JOIN request_engine.communication_replies r
                        ON r.organization_id = s.organization_id
                       AND r.communication_task_id = s.communication_task_id
                     WHERE s.organization_id = :org AND s.occurrence_id = :occurrence
                       AND s.due_at < :due
                  ),
                  EXISTS (
                    SELECT 1 FROM request_engine.notification_steps s
                      JOIN request_engine.communication_deliveries d
                        ON d.organization_id = s.organization_id
                       AND d.communication_task_id = s.communication_task_id
                     WHERE s.organization_id = :org AND s.occurrence_id = :occurrence
                       AND s.due_at < :due AND d.status IN ('accepted', 'delivered')
                  )
                """
            ),
            {"org": org, "occurrence": row["occurrence_id"], "due": row["due_at"]},
        )
    ).one()
    return bool(result[0]), bool(result[1])


async def _step_row(
    session: AsyncSession, org: UUID, step_id: UUID, *, lock: bool
) -> RowMapping | None:
    sql = """
        SELECT s.id, s.occurrence_id, s.purpose, s.template_key, s.due_at, s.expires_at,
               s.optional, s.dispatch_spread_seconds, s.status, s.sender_hint, s.fire_at,
               s.task_dedupe_key, s.render_extra, s.channel, s.unless_replied,
               o.status AS occurrence_status, o.source_kind, o.source_id, o.generation,
               o.recipient_party_id, o.task_source_kind, o.task_dedupe_prefix,
               o.render_context, o.task_source_id, o.task_not_before, o.channel_policy,
               o.sender_hint AS occurrence_sender_hint
          FROM request_engine.notification_steps s
          JOIN request_engine.notification_occurrences o
            ON o.organization_id = s.organization_id AND o.id = s.occurrence_id
         WHERE s.organization_id = :org AND s.id = :id
    """
    if lock:
        sql += " FOR UPDATE OF s"
    return (await session.execute(text(sql), {"org": org, "id": step_id})).mappings().first()


async def _task_channel_policy(
    session: AsyncSession, org: UUID, row: RowMapping
) -> dict[str, object] | None:
    """A pinned step uses exactly its channel; a domain policy (the service's) is used as
    is (an organization row only switches the purpose off, as before N1); otherwise the
    organization row or the patient-transactional default."""

    purpose = str(row["purpose"])
    channel = cast(str | None, row["channel"])
    domain_policy = cast(dict[str, object] | None, row["channel_policy"])
    if channel is not None or domain_policy is not None:
        if (
            await notice_channel_policy(
                session, organization_id=org, purpose=purpose, service_policy={}
            )
            is None
        ):
            return None
        return {"channels": [channel]} if channel is not None else domain_policy
    return await notice_channel_policy(
        session, organization_id=org, purpose=purpose, service_policy={}
    )


async def _write_task(
    session: AsyncSession,
    org: UUID,
    row: RowMapping,
    fresh_context: dict[str, object] | None,
    db_now: datetime,
    step_id: UUID,
) -> tuple[UUID | None, str | None]:
    purpose = str(row["purpose"])
    expires_at = cast(datetime | None, row["expires_at"])
    channel_policy = await _task_channel_policy(session, org, row)
    if channel_policy is None:
        return None, "purpose_disabled"
    context = (
        fresh_context
        if fresh_context is not None
        else cast(dict[str, object], row["render_context"])
    )
    context = {**context, **cast(dict[str, object], row["render_extra"])}
    dedupe_key = cast(str | None, row["task_dedupe_key"]) or (
        f"{row['task_dedupe_prefix']}:{step_id}:v1"
    )
    try:
        await validate_recipient_and_contact_point(
            session,
            organization_id=org,
            recipient_party_id=cast(UUID, row["recipient_party_id"]),
            contact_point_id=None,
        )
        task, created = await insert_or_reuse_communication_task(
            session,
            CommunicationTaskIntent(
                organization_id=org,
                recipient_party_id=cast(UUID, row["recipient_party_id"]),
                contact_point_id=None,
                purpose=purpose,
                source_kind=str(row["task_source_kind"]),
                source_id=cast(UUID | None, row["task_source_id"]) or step_id,
                channel_policy=channel_policy,
                template_key=str(row["template_key"]),
                template_version=1,
                render_context=context,
                dedupe_key=dedupe_key,
                not_before=cast(datetime, row["due_at"]) if row["task_not_before"] else None,
                expires_at=expires_at,
            ),
        )
    except RecipientNotFound:
        return None, "recipient_unavailable"
    except ChannelPurposeDisabled:
        return None, "purpose_disabled"
    except CommunicationDedupeConflict:
        return None, "dedupe_conflict"
    if created:
        # N3: the caller's explicit sender, else the business's rule for the purpose /
        # category; copied onto the step and the task (opaque for the engine).
        sender = cast(str | None, row["occurrence_sender_hint"])
        if sender is None:
            sender = (await current_delivery_settings(session, org)).settings.sender_for(purpose)
        if sender is not None:
            await session.execute(
                text(
                    "UPDATE request_engine.communication_tasks SET sender_hint = :hint "
                    "WHERE organization_id = :org AND id = :task"
                ),
                {"hint": sender, "org": org, "task": task.id},
            )
            await session.execute(
                text(
                    "UPDATE request_engine.notification_steps SET sender_hint = :hint "
                    "WHERE organization_id = :org AND id = :step"
                ),
                {"hint": sender, "org": org, "step": step_id},
            )
        spread = timedelta(seconds=cast(int, row["dispatch_spread_seconds"]))
        await schedule_action(
            session,
            organization_id=org,
            owner_module="communications",
            action_type="dispatch_task",
            action_version=1,
            subject_kind="CommunicationTask",
            subject_id=task.id,
            dedupe_key=f"communications:dispatch:{task.id}:v1",
            execute_at=spread_later(db_now, task.id, spread, deadlines=(expires_at,)),
            payload={"communication_task_id": str(task.id)},
            max_attempts=8,
        )
    return task.id, None


async def _mark_step(
    session: AsyncSession,
    org: UUID,
    step_id: UUID,
    status: str,
    reason: str | None,
    task_id: UUID | None,
) -> None:
    await session.execute(
        text(
            """
            UPDATE request_engine.notification_steps
               SET status = :status, skip_reason = :reason,
                   communication_task_id = COALESCE(:task, communication_task_id),
                   updated_at = clock_timestamp()
             WHERE organization_id = :org AND id = :id AND status = 'planned'
            """
        ),
        {"org": org, "id": step_id, "status": status, "reason": reason, "task": task_id},
    )


async def _complete_if_done(session: AsyncSession, org: UUID, occurrence_id: UUID) -> None:
    remaining = (
        await session.execute(
            text(
                "SELECT 1 FROM request_engine.notification_steps WHERE organization_id = :org "
                "AND occurrence_id = :id AND status = 'planned' LIMIT 1"
            ),
            {"org": org, "id": occurrence_id},
        )
    ).first()
    if remaining is None:
        await _set_occurrence(session, org, occurrence_id, "completed", None)


__all__ = ["NotificationStepFire", "PostgresNotificationScheduler", "ProgramInvalid"]
