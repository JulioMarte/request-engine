"""Materialize patient notices after the Booking/Catalog fact has committed.

Each notice is one tenant transaction: resolve the channel policy, create the
CommunicationTask under a deterministic dedupe key and schedule its first
``dispatch_task``. Replays of the same lifecycle/closure fact find the dedupe key and
do nothing, so the worker may retry the Outbox message safely.

Channel policy precedence for these purposes (they have no task-level policy of their
own): an organization row for the purpose wins (``enabled = false`` creates nothing;
``enabled = true`` freezes the patient-transactional sentinel so dispatch resolves the
organization's ordered channels), else the service's booking ``channel_policy``, else
the hardcoded default ``whatsapp, sms, email``.
"""

from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.contracts.patient_notices import (
    FollowUpSource,
    ReservationNotice,
)
from request_engine.modules.communications.adapters.db.organization_channel_policy_reader import (
    read_purpose_row,
)
from request_engine.modules.communications.adapters.db.reservation_lifecycle_intent import (
    cancel_pending_tasks,
)
from request_engine.modules.communications.adapters.db.task_store import (
    CommunicationTaskIntent,
    insert_or_reuse_communication_task,
    validate_recipient_and_contact_point,
)
from request_engine.modules.communications.application.errors import (
    CommunicationDedupeConflict,
    RecipientNotFound,
)
from request_engine.modules.communications.contracts.patient_notices import (
    ClosureNotice,
    PreviousSlot,
)
from request_engine.modules.communications.domain.delivery_policy import (
    patient_transactional_channel_policy,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.scheduling.store import schedule_action


def notice_render_context(notice: ReservationNotice) -> dict[str, object]:
    snapshot = notice.snapshot
    context = notice.context
    return {
        "reservation_id": str(snapshot.reservation_id),
        "revision": snapshot.revision,
        "start_at": snapshot.start_at.isoformat(),
        "end_at": snapshot.end_at.isoformat(),
        "location_id": str(snapshot.location_id) if snapshot.location_id else None,
        "location_name": context.location_name,
        "timezone": context.timezone,
        "service_name": context.service_name,
        "offering_id": str(context.offering_id),
        "offering_version_id": str(context.offering_version_id),
        "offering_key": context.offering_key,
        "resource_names": list(context.resource_names),
    }


class PostgresPatientNoticeIntent:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def notify_business_reschedule(
        self, notice: ReservationNotice, *, previous: PreviousSlot
    ) -> None:
        snapshot = notice.snapshot
        if snapshot.status != "confirmed":
            return
        await self._create(
            notice,
            purpose="reservation_changed",
            template_key="reservation_changed.rescheduled",
            dedupe_key=(
                f"reservation:{snapshot.reservation_id}:changed:rescheduled:{snapshot.revision}:v1"
            ),
            render_context={
                **notice_render_context(notice),
                "reason": "rescheduled_by_business",
                "previous_start_at": previous.start_at.isoformat(),
                "previous_end_at": previous.end_at.isoformat(),
                "previous_location_id": (
                    str(previous.location_id) if previous.location_id else None
                ),
            },
            not_before=None,
            expires_at=snapshot.start_at,
        )

    async def notify_business_cancellation(self, notice: ReservationNotice) -> None:
        snapshot = notice.snapshot
        if snapshot.status != "cancelled":
            return
        await self._create(
            notice,
            purpose="reservation_cancelled",
            template_key="reservation_cancelled",
            dedupe_key=f"reservation:{snapshot.reservation_id}:cancelled:v1",
            render_context={
                **notice_render_context(notice),
                "reason": "cancelled_by_business",
            },
            not_before=None,
            expires_at=snapshot.start_at,
        )

    async def notify_closure(self, notice: ReservationNotice, *, closure: ClosureNotice) -> None:
        snapshot = notice.snapshot
        if snapshot.status != "confirmed":
            return
        await self._create(
            notice,
            purpose="reservation_changed",
            template_key="reservation_changed.day_closed",
            dedupe_key=(
                f"reservation:{snapshot.reservation_id}:changed:day-closed:"
                f"{closure.closure_id}:{snapshot.start_at.isoformat()}:v1"
            ),
            render_context={
                **notice_render_context(notice),
                "reason": "day_closed",
                "closure_kind": closure.kind,
                "closure_id": str(closure.closure_id),
                "closure_start_at": closure.start_at.isoformat(),
                "closure_end_at": closure.end_at.isoformat(),
            },
            not_before=None,
            expires_at=snapshot.start_at,
        )

    async def schedule_follow_up(self, source: FollowUpSource) -> None:
        days = source.follow_up_after_days
        if source.attended_at is None or days is None or source.has_later_reservation:
            return
        due_at = source.attended_at + timedelta(days=days)
        context = notice_render_context(source.notice)
        for key in ("revision", "start_at", "end_at"):
            del context[key]
        await self._create(
            source.notice,
            purpose="follow_up_due",
            template_key="follow_up_due",
            # One recall per attended visit, whichever attendance fact arrives first.
            dedupe_key=f"reservation:{source.notice.snapshot.reservation_id}:follow-up:v1",
            render_context={
                **context,
                "last_visit_at": source.attended_at.isoformat(),
                "follow_up_after_days": days,
                "due_at": due_at.isoformat(),
            },
            not_before=due_at,
            expires_at=None,
            past_start_allowed=True,
        )

    async def withdraw_superseded_follow_ups(self, notice: ReservationNotice) -> None:
        snapshot = notice.snapshot
        if snapshot.status != "confirmed":
            return
        async with tenant_transaction(self._session_factory, snapshot.organization_id) as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT id
                        FROM request_engine.communication_tasks
                        WHERE organization_id = :organization_id
                          AND purpose = 'follow_up_due'
                          AND status = 'pending'
                          AND recipient_party_id = :subject_party_id
                          AND render_context->>'offering_id' = :offering_id
                          AND source_id IS DISTINCT FROM :reservation_id
                        ORDER BY id
                        FOR UPDATE
                        """
                    ),
                    {
                        "organization_id": snapshot.organization_id,
                        "subject_party_id": snapshot.subject_party_id,
                        "offering_id": str(notice.context.offering_id),
                        "reservation_id": snapshot.reservation_id,
                    },
                )
            ).all()
            await cancel_pending_tasks(
                session, snapshot.organization_id, tuple(cast(UUID, row[0]) for row in rows)
            )

    async def _create(
        self,
        notice: ReservationNotice,
        *,
        purpose: str,
        template_key: str,
        dedupe_key: str,
        render_context: dict[str, object],
        not_before: datetime | None,
        expires_at: datetime | None,
        past_start_allowed: bool = False,
    ) -> None:
        snapshot = notice.snapshot
        async with tenant_transaction(self._session_factory, snapshot.organization_id) as session:
            db_now = cast(
                datetime,
                (await session.execute(text("SELECT clock_timestamp()"))).scalar_one(),
            )
            if not past_start_allowed and snapshot.start_at <= db_now:
                return
            if await _dedupe_key_exists(session, snapshot.organization_id, dedupe_key):
                return
            channel_policy = await _notice_channel_policy(
                session,
                organization_id=snapshot.organization_id,
                purpose=purpose,
                service_policy=snapshot.notification_plan.channel_policy,
            )
            if channel_policy is None:
                return
            try:
                await validate_recipient_and_contact_point(
                    session,
                    organization_id=snapshot.organization_id,
                    recipient_party_id=snapshot.subject_party_id,
                    contact_point_id=None,
                )
                task, created = await insert_or_reuse_communication_task(
                    session,
                    CommunicationTaskIntent(
                        organization_id=snapshot.organization_id,
                        recipient_party_id=snapshot.subject_party_id,
                        contact_point_id=None,
                        purpose=purpose,
                        source_kind="Reservation",
                        source_id=snapshot.reservation_id,
                        channel_policy=channel_policy,
                        template_key=template_key,
                        template_version=1,
                        render_context=render_context,
                        dedupe_key=dedupe_key,
                        not_before=not_before,
                        expires_at=expires_at,
                    ),
                )
            except (RecipientNotFound, CommunicationDedupeConflict):
                # An inactive patient is not contacted; a concurrent replay with a newer
                # snapshot already recorded this notice generation.
                return
            if not created:
                return
            await schedule_action(
                session,
                organization_id=snapshot.organization_id,
                owner_module="communications",
                action_type="dispatch_task",
                action_version=1,
                subject_kind="CommunicationTask",
                subject_id=task.id,
                dedupe_key=f"communications:dispatch:{task.id}:v1",
                execute_at=max(not_before, db_now) if not_before is not None else db_now,
                payload={"communication_task_id": str(task.id)},
                max_attempts=8,
            )


async def _dedupe_key_exists(session: AsyncSession, organization_id: UUID, dedupe_key: str) -> bool:
    return cast(
        bool,
        (
            await session.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM request_engine.communication_tasks "
                    "WHERE organization_id = :organization_id AND dedupe_key = :dedupe_key)"
                ),
                {"organization_id": organization_id, "dedupe_key": dedupe_key},
            )
        ).scalar_one(),
    )


async def _notice_channel_policy(
    session: AsyncSession,
    *,
    organization_id: UUID,
    purpose: str,
    service_policy: dict[str, object],
) -> dict[str, object] | None:
    row = await read_purpose_row(session, organization_id=organization_id, purpose=purpose)
    if row is not None:
        return patient_transactional_channel_policy() if row["enabled"] is True else None
    channels = service_policy.get("channels")
    if isinstance(channels, list) and channels:
        return service_policy
    return patient_transactional_channel_policy()
