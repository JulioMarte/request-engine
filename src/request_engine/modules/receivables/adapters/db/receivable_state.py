"""Shared in-transaction reads and the reminder (re)plan of one receivable.

Every caller already holds the receivable row ``FOR UPDATE`` (the serialization root)
before ``replan``; notice rows are only touched after it.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.communications.contracts.communication_preferences import (
    CommunicationPreferences,
)
from request_engine.modules.communications.contracts.notification_programs import (
    NotificationScheduler,
    OccurrenceRequest,
    ProgramStep,
)
from request_engine.modules.receivables.application.commands import (
    PlannedNoticeView,
    Receivable,
    ReminderPolicyState,
)
from request_engine.modules.receivables.contracts.notices import (
    NOTICES_WITHDRAWN_EVENT,
    PAYMENT_NOTICE_SOURCE_KIND,
    PAYMENT_PROGRAM_KEY,
    RECEIVABLE_SOURCE_KIND,
)
from request_engine.modules.receivables.domain.reminders import (
    DEFAULT_TIMEZONE,
    ReceivableStatus,
    ReminderPolicy,
    Resolution,
    reminder_steps,
    resolve_zone,
)
from request_engine.platform.outbox.postgres import append_outbox

# A reminder that could not go out within a day is no longer worth sending.
NOTICE_LIFETIME = timedelta(days=1)
# Many reminders share one planned minute (09:00): spread them over 10 minutes.
NOTICE_DISPATCH_SPREAD = timedelta(minutes=10)

RECEIVABLE_COLUMNS = """
    r.id, r.external_ref, r.party_id, p.display_name AS party_display_name, r.resolution,
    r.amount, r.currency, r.concept, r.due_date, r.status, r.status_source, r.payment_url,
    r.revision, r.created_at, r.updated_at, r.settled_at
"""
RECEIVABLE_FROM = """
    FROM request_engine.receivables r
    LEFT JOIN request_engine.parties p
      ON p.organization_id = r.organization_id AND p.id = r.party_id
"""


async def planned_notices(
    session: AsyncSession,
    organization_id: UUID,
    receivable_ids: list[UUID],
    scheduler: NotificationScheduler,
) -> dict[UUID, tuple[PlannedNoticeView, ...]]:
    """Reminders still ahead: notification steps (N1) plus legacy notices planned before
    0039 for the receivable's current revision (drained by their own actions)."""

    if not receivable_ids:
        return {}
    rows = (
        await session.execute(
            text(
                """
                SELECT n.receivable_id, n.purpose, n.due_at
                  FROM request_engine.receivable_notices n
                  JOIN request_engine.receivables r
                    ON r.organization_id = n.organization_id AND r.id = n.receivable_id
                 WHERE n.organization_id = :org
                   AND n.receivable_id = ANY(CAST(:ids AS uuid[]))
                   AND n.status = 'planned' AND n.plan_revision = r.revision
                """
            ),
            {"org": organization_id, "ids": [str(value) for value in receivable_ids]},
        )
    ).all()
    result: dict[UUID, list[PlannedNoticeView]] = {}
    for receivable_id, purpose, due_at in rows:
        result.setdefault(cast(UUID, receivable_id), []).append(
            PlannedNoticeView(purpose=str(purpose), due_at=cast(datetime, due_at))
        )
    steps = await scheduler.planned_steps(
        session,
        organization_id=organization_id,
        source_kind=RECEIVABLE_SOURCE_KIND,
        source_ids=tuple(receivable_ids),
    )
    for receivable_id, planned in steps.items():
        result.setdefault(receivable_id, []).extend(
            PlannedNoticeView(purpose=item.purpose, due_at=item.due_at) for item in planned
        )
    return {
        key: tuple(sorted(value, key=lambda item: (item.due_at, item.purpose)))
        for key, value in result.items()
    }


def receivable_from_row(row: RowMapping, notices: tuple[PlannedNoticeView, ...] = ()) -> Receivable:
    return Receivable(
        receivable_id=row["id"],
        external_ref=row["external_ref"],
        party_id=row["party_id"],
        party_display_name=row["party_display_name"],
        resolution=Resolution(row["resolution"]),
        amount=row["amount"],
        currency=row["currency"],
        concept=row["concept"],
        due_date=row["due_date"],
        status=ReceivableStatus(row["status"]),
        status_source=row["status_source"],
        payment_url=row["payment_url"],
        revision=int(row["revision"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        settled_at=row["settled_at"],
        planned_notices=notices,
    )


async def load_receivable(
    session: AsyncSession,
    organization_id: UUID,
    receivable_id: UUID,
    scheduler: NotificationScheduler,
) -> Receivable | None:
    row = (
        (
            await session.execute(
                text(
                    f"SELECT {RECEIVABLE_COLUMNS} {RECEIVABLE_FROM} "
                    "WHERE r.organization_id = :org AND r.id = :id"
                ),
                {"org": organization_id, "id": receivable_id},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    notices = await planned_notices(session, organization_id, [receivable_id], scheduler)
    return receivable_from_row(row, notices.get(receivable_id, ()))


async def read_policy_state(session: AsyncSession, organization_id: UUID) -> ReminderPolicyState:
    row = (
        (
            await session.execute(
                text(
                    """
                    SELECT o.default_timezone, q.timezone AS quiet_timezone, rp.*
                      FROM request_engine.organizations o
                      LEFT JOIN request_engine.receivable_reminder_policies rp
                        ON rp.organization_id = o.id
                      LEFT JOIN request_engine.organization_quiet_hours q
                        ON q.organization_id = o.id
                     WHERE o.id = :org
                    """
                ),
                {"org": organization_id},
            )
        )
        .mappings()
        .one()
    )
    if row["revision"] is None:
        policy = ReminderPolicy()
        revision = 0
    else:
        policy = ReminderPolicy(
            enabled=bool(row["enabled"]),
            days_before=int(row["days_before"]),
            on_due_date=bool(row["on_due_date"]),
            overdue_every_days=int(row["overdue_every_days"]),
            overdue_max=int(row["overdue_max"]),
            send_local_time=row["send_local_time"],
            timezone=row["timezone"],
            allowed_payment_domains=tuple(row["allowed_payment_domains"]),
        )
        revision = int(row["revision"])
    effective = (
        policy.timezone or row["default_timezone"] or row["quiet_timezone"] or DEFAULT_TIMEZONE
    )
    return ReminderPolicyState(policy=policy, effective_timezone=effective, revision=revision)


async def party_opted_out(
    session: AsyncSession,
    organization_id: UUID,
    party_id: UUID,
    preferences: CommunicationPreferences,
) -> bool:
    """The person's explicit billing choice (Communications preferences, N2) wins; a
    receivables opt-out recorded before N2 counts while no such choice exists."""

    explicit = await preferences.explicit_choice(
        session, organization_id=organization_id, party_id=party_id, category="billing"
    )
    if explicit is not None:
        return not explicit
    value = (
        await session.execute(
            text(
                "SELECT opted_out FROM request_engine.receivable_reminder_opt_outs "
                "WHERE organization_id = :org AND party_id = :party"
            ),
            {"org": organization_id, "party": party_id},
        )
    ).scalar_one_or_none()
    return value is True


async def withdraw_notices(
    session: AsyncSession, organization_id: UUID, receivable_id: UUID, notice_ids: list[UUID]
) -> None:
    """Tell Communications (after commit) to cancel these notices' pending tasks."""

    if not notice_ids:
        return
    await append_outbox(
        session,
        organization_id=organization_id,
        event_type=NOTICES_WITHDRAWN_EVENT,
        aggregate_kind="Receivable",
        aggregate_id=receivable_id,
        payload={"notice_ids": [str(value) for value in notice_ids]},
    )


async def replan(
    session: AsyncSession,
    *,
    organization_id: UUID,
    receivable: dict[str, Any],
    policy: ReminderPolicyState,
    scheduler: NotificationScheduler,
    preferences: CommunicationPreferences,
) -> None:
    """Supersede older plans and open the current revision's reminder occurrence.

    ``receivable`` is the locked row after its write: ``id``, ``revision``, ``status``,
    ``party_id``, ``due_date``. Legacy notices (planned before 0039) of older revisions
    are cancelled and withdrawn as before. The current plan is one Communications
    occurrence (program ``receivables.payment_reminders``, generation = revision) whose
    steps are the policy ladder; opening it stops the previous generation (its planned
    steps and still-pending tasks) in this same transaction. A receivable that is no
    longer remindable (paid, cancelled, unresolved, opted out) stops its occurrences.
    """

    receivable_id = cast(UUID, receivable["id"])
    revision = int(receivable["revision"])
    superseded = (
        await session.execute(
            text(
                """
                UPDATE request_engine.receivable_notices
                   SET status = CASE WHEN status = 'planned' THEN 'cancelled' ELSE status END,
                       updated_at = clock_timestamp()
                 WHERE organization_id = :org AND receivable_id = :id
                   AND plan_revision < :revision AND status IN ('planned', 'created')
                RETURNING id
                """
            ),
            {"org": organization_id, "id": receivable_id, "revision": revision},
        )
    ).all()
    await withdraw_notices(
        session, organization_id, receivable_id, [cast(UUID, row[0]) for row in superseded]
    )
    party_id = receivable["party_id"]
    reason = None
    if receivable["status"] != ReceivableStatus.PENDING.value:
        reason = "not_pending"
    elif party_id is None:
        reason = "unresolved"
    elif await party_opted_out(session, organization_id, cast(UUID, party_id), preferences):
        reason = "opted_out"
    if reason is not None:
        await scheduler.stop_occurrences(
            session,
            organization_id=organization_id,
            source_kind=RECEIVABLE_SOURCE_KIND,
            source_id=receivable_id,
            reason=reason,
        )
        return
    zone = policy.effective_timezone
    await scheduler.open_occurrence(
        session,
        OccurrenceRequest(
            organization_id=organization_id,
            program_key=PAYMENT_PROGRAM_KEY,
            source_kind=RECEIVABLE_SOURCE_KIND,
            source_id=receivable_id,
            generation=str(revision),
            anchor_at=datetime.combine(
                cast(date, receivable["due_date"]), time(0, 0), tzinfo=resolve_zone(zone)
            ),
            timezone=zone,
            recipient_party_id=cast(UUID, party_id),
            steps=program_steps(policy),
            task_source_kind=PAYMENT_NOTICE_SOURCE_KIND,
            task_dedupe_prefix="receivable-notice",
            render_context={"receivable_id": str(receivable_id), "timezone": zone},
        ),
    )


def program_steps(policy: ReminderPolicyState) -> tuple[ProgramStep, ...]:
    """The receivables reminder policy as Communications program steps."""

    return tuple(
        ProgramStep(
            purpose=item.purpose.value,
            offset_days=item.offset_days,
            local_time=policy.policy.send_local_time,
            expires_after=NOTICE_LIFETIME,
            dispatch_spread=NOTICE_DISPATCH_SPREAD,
        )
        for item in reminder_steps(policy.policy)
    )
