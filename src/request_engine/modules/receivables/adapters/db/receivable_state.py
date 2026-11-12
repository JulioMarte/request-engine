"""Shared in-transaction reads and the reminder (re)plan of one receivable.

Every caller already holds the receivable row ``FOR UPDATE`` (the serialization root)
before ``replan``; notice rows are only touched after it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.receivables.application.commands import (
    PlannedNoticeView,
    Receivable,
    ReminderPolicyState,
)
from request_engine.modules.receivables.contracts.notices import (
    NOTICES_WITHDRAWN_EVENT,
    PAYMENT_NOTICE_ACTION_VERSION,
    PAYMENT_NOTICE_SEND_ACTION,
)
from request_engine.modules.receivables.domain.reminders import (
    DEFAULT_TIMEZONE,
    ReceivableStatus,
    ReminderPolicy,
    Resolution,
    plan_notices,
)
from request_engine.platform.outbox.postgres import append_outbox
from request_engine.platform.scheduling.store import schedule_action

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
    session: AsyncSession, organization_id: UUID, receivable_ids: list[UUID]
) -> dict[UUID, tuple[PlannedNoticeView, ...]]:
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
                 ORDER BY n.due_at, n.purpose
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
    return {key: tuple(value) for key, value in result.items()}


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
    session: AsyncSession, organization_id: UUID, receivable_id: UUID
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
    notices = await planned_notices(session, organization_id, [receivable_id])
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


async def party_opted_out(session: AsyncSession, organization_id: UUID, party_id: UUID) -> bool:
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
) -> None:
    """Supersede older plans and plan the current revision's reminders still ahead.

    ``receivable`` is the locked row after its write: ``id``, ``revision``, ``status``,
    ``party_id``, ``due_date``. Superseded planned notices are cancelled; they and the
    already created ones are withdrawn (Communications cancels only still-pending tasks).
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
    if receivable["status"] != ReceivableStatus.PENDING.value or party_id is None:
        return
    if await party_opted_out(session, organization_id, cast(UUID, party_id)):
        return
    now = cast(datetime, (await session.execute(text("SELECT clock_timestamp()"))).scalar_one())
    for item in plan_notices(
        due_date=receivable["due_date"],
        policy=policy.policy,
        timezone=policy.effective_timezone,
        now=now,
    ):
        notice_id = cast(
            UUID,
            (
                await session.execute(
                    text(
                        """
                        INSERT INTO request_engine.receivable_notices (
                            organization_id, receivable_id, plan_revision, purpose, ordinal,
                            due_at
                        ) VALUES (:org, :id, :revision, :purpose, :ordinal, :due_at)
                        RETURNING id
                        """
                    ),
                    {
                        "org": organization_id,
                        "id": receivable_id,
                        "revision": revision,
                        "purpose": item.purpose.value,
                        "ordinal": item.ordinal,
                        "due_at": item.due_at,
                    },
                )
            ).scalar_one(),
        )
        await schedule_action(
            session,
            organization_id=organization_id,
            owner_module="receivables",
            action_type=PAYMENT_NOTICE_SEND_ACTION,
            action_version=PAYMENT_NOTICE_ACTION_VERSION,
            dedupe_key=f"receivables:payment-notice:{notice_id}:v1",
            execute_at=item.due_at,
            payload={"notice_id": str(notice_id), "plan_revision": revision},
            subject_kind="ReceivableNotice",
            subject_id=notice_id,
        )
