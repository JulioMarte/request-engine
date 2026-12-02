"""Materialize patient notices after the Booking/Catalog fact has committed.

Each notice is one tenant transaction: resolve the channel policy, create the
CommunicationTask under a deterministic dedupe key and schedule its first
``dispatch_task``. Replays of the same lifecycle/closure fact find the dedupe key and
do nothing, so the worker may retry the Outbox message safely. The first dispatch is
spread after the planned instant by a deterministic per-task offset
(``domain/send_spreading``: business change 0-2 min, closed day 0-20 min, follow-up
recall 0-60 min after due) so automated notices do not leave one WhatsApp number in a
burst.

Channel policy precedence for these purposes (they have no task-level policy of their
own): an organization row for the purpose wins (``enabled = false`` creates nothing;
``enabled = true`` freezes the patient-transactional sentinel so dispatch resolves the
organization's ordered channels), else the service's booking ``channel_policy``, else
the hardcoded default ``whatsapp, sms, email``.
"""

from datetime import datetime, timedelta
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.contracts.patient_notices import (
    FollowUpSource,
    ReservationNotice,
)
from request_engine.modules.communications.adapters.db.appointment_due_checks import (
    FOLLOW_UP_PROGRAM,
    FOLLOW_UP_SOURCE_KIND,
    REMINDERS_PROGRAM,
    RESERVATION_SOURCE_KIND,
)
from request_engine.modules.communications.adapters.db.notification_scheduler import (
    PostgresNotificationScheduler,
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
    OccurrenceRequest,
    ProgramStep,
)
from request_engine.modules.communications.contracts.patient_notices import (
    ClosureNotice,
    FollowUpRecallGuard,
    PreviousSlot,
)
from request_engine.modules.communications.domain.errors import ChannelPurposeDisabled
from request_engine.modules.communications.domain.quiet_hours import valid_timezone
from request_engine.modules.communications.domain.send_spreading import (
    BUSINESS_CHANGE_SPREAD,
    DAY_CLOSED_SPREAD,
    FOLLOW_UP_SPREAD,
    spread_later,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.default_timezone import PLATFORM_DEFAULT_TIMEZONE
from request_engine.platform.scheduling.store import schedule_action

_SCHEDULER = PostgresNotificationScheduler()


def _zone(value: object) -> str:
    return value if isinstance(value, str) and valid_timezone(value) else PLATFORM_DEFAULT_TIMEZONE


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
        # Same notice words as the appointment intents; service_name and location_name
        # above are the same values read through the notice context.
        "resource_name": snapshot.resource_name,
        "location_address": snapshot.location_address,
        "patient_name": snapshot.patient_name,
    }


class PostgresPatientNoticeIntent:
    def __init__(
        self, session_factory: SessionFactory, *, follow_up_guard: FollowUpRecallGuard
    ) -> None:
        self._session_factory = session_factory
        # Booking's single "return visit pending" definition (later, confirmed, not a
        # no-show), shared with the dispatch-time re-check.
        self._follow_up_guard = follow_up_guard

    async def notify_business_reschedule(
        self,
        notice: ReservationNotice,
        *,
        previous: PreviousSlot,
        patient_reason: str | None = None,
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
                "patient_reason": patient_reason,
                "previous_start_at": previous.start_at.isoformat(),
                "previous_end_at": previous.end_at.isoformat(),
                "previous_location_id": (
                    str(previous.location_id) if previous.location_id else None
                ),
            },
            not_before=None,
            expires_at=snapshot.start_at,
            spread=BUSINESS_CHANGE_SPREAD,
        )

    async def notify_business_cancellation(
        self, notice: ReservationNotice, *, patient_reason: str | None = None
    ) -> None:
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
                "patient_reason": patient_reason,
            },
            not_before=None,
            expires_at=snapshot.start_at,
            spread=BUSINESS_CHANGE_SPREAD,
        )

    async def notify_closure(
        self, affected: tuple[ReservationNotice, ...], *, closure: ClosureNotice
    ) -> None:
        """One ``day_closed`` notice per subject, not one per covered Reservation.

        The earliest covered confirmed Reservation of the subject is the anchor
        (``source_id`` and the reservation fields of render_context);
        ``affected_count`` / ``affected_reservation_ids`` list every covered
        Reservation of that subject. The dedupe key is per subject and closure, so a
        replay whose anchor changed (the first one was cancelled meanwhile) still
        creates nothing new.
        """

        by_subject: dict[UUID, list[ReservationNotice]] = {}
        for notice in affected:
            if notice.snapshot.status == "confirmed":
                by_subject.setdefault(notice.snapshot.subject_party_id, []).append(notice)
        for subject_party_id, notices in by_subject.items():
            notices.sort(
                key=lambda item: (item.snapshot.start_at, str(item.snapshot.reservation_id))
            )
            anchor = notices[0]
            await self._create(
                anchor,
                purpose="reservation_changed",
                template_key="reservation_changed.day_closed",
                dedupe_key=(f"party:{subject_party_id}:changed:day-closed:{closure.closure_id}:v1"),
                render_context={
                    **notice_render_context(anchor),
                    "reason": "day_closed",
                    "patient_reason": closure.patient_reason,
                    "closure_kind": closure.kind,
                    "closure_id": str(closure.closure_id),
                    "closure_start_at": closure.start_at.isoformat(),
                    "closure_end_at": closure.end_at.isoformat(),
                    "affected_count": len(notices),
                    "affected_reservation_ids": [
                        str(item.snapshot.reservation_id) for item in notices
                    ],
                },
                not_before=None,
                expires_at=anchor.snapshot.start_at,
                # One closure notifies many patients at once: spread them.
                spread=DAY_CLOSED_SPREAD,
            )

    async def notify_no_show(self, notice: ReservationNotice) -> None:
        """One blame-free offer of another date the same day (owner decision 2026-11-30).

        Booking already said it is due (no-show today, not inside a closure). One per
        appointment (dedupe key), useful until the end of the appointment's local day,
        WhatsApp only unless the organization row orders its channels (an email or SMS
        hours later would not be the same-day conversation the assistant answers).
        """

        snapshot = notice.snapshot
        if snapshot.status != "confirmed":
            return
        zone = ZoneInfo(_zone(notice.context.timezone))
        day = snapshot.start_at.astimezone(zone).date()
        await self._create(
            notice,
            purpose="appointment_no_show",
            template_key="appointment_no_show",
            dedupe_key=f"reservation:{snapshot.reservation_id}:no-show:v1",
            render_context=notice_render_context(notice),
            not_before=None,
            expires_at=datetime.combine(day + timedelta(days=1), datetime.min.time(), zone),
            spread=BUSINESS_CHANGE_SPREAD,
            after_start=True,
            default_policy={"channels": ["whatsapp"]},
        )

    async def withdraw_closed_time_reminders(self, affected: tuple[ReservationNotice, ...]) -> None:
        """Cancel the not-yet-sent reminder / attendance tasks of covered appointments.

        A step that fires after the closure is refused by Booking's step guard
        (``inside_closure``); this covers the task a step already wrote and that still
        waits for its dispatch (quiet hours, the send spread). Planned steps stay: if the
        closure is lifted before they fire they are due again.
        """

        by_org: dict[UUID, list[UUID]] = {}
        for notice in affected:
            by_org.setdefault(notice.snapshot.organization_id, []).append(
                notice.snapshot.reservation_id
            )
        for organization_id, reservation_ids in by_org.items():
            async with tenant_transaction(self._session_factory, organization_id) as session:
                rows = (
                    await session.execute(
                        text(
                            """
                            SELECT t.id FROM request_engine.communication_tasks t
                              JOIN request_engine.notification_steps s
                                ON s.organization_id = t.organization_id
                               AND s.communication_task_id = t.id
                              JOIN request_engine.notification_occurrences o
                                ON o.organization_id = s.organization_id
                               AND o.id = s.occurrence_id
                             WHERE o.organization_id = :org
                               AND o.program_key = :program
                               AND o.source_kind = :source_kind
                               AND o.source_id = ANY(CAST(:reservations AS uuid[]))
                               AND t.status = 'pending'
                             ORDER BY t.id FOR UPDATE OF t
                            """
                        ),
                        {
                            "org": organization_id,
                            "program": REMINDERS_PROGRAM,
                            "source_kind": RESERVATION_SOURCE_KIND,
                            "reservations": [str(value) for value in reservation_ids],
                        },
                    )
                ).all()
                await cancel_pending_tasks(
                    session, organization_id, tuple(cast(UUID, row[0]) for row in rows)
                )

    async def schedule_follow_up(self, source: FollowUpSource) -> None:
        await self._follow_up(
            source,
            # One recall per attended visit, whichever attendance fact arrives first.
            dedupe_key=f"reservation:{source.notice.snapshot.reservation_id}:follow-up:v1",
            restored_by=None,
        )

    async def restore_follow_up(
        self, source: FollowUpSource, *, released_reservation_id: UUID
    ) -> None:
        """Bring back a visit's recall after the Reservation that superseded it was
        released (cancelled or no-show).

        A withdrawn task stays ``cancelled`` (terminal, audit trail); the restored recall
        is a NEW task under ``reservation:{visit}:follow-up:restored:{released}:v1``.
        The released Reservation is the generation discriminator: each superseding
        Reservation can restore the recall at most once, an Outbox replay is a no-op,
        and the original key's uniqueness is never violated. Nothing is restored while
        any non-cancelled recall of the visit exists (pending, delivering, completed or
        failed): a recall already sent or in flight is never duplicated.
        """

        await self._follow_up(
            source,
            dedupe_key=(
                f"reservation:{source.notice.snapshot.reservation_id}:follow-up:restored:"
                f"{released_reservation_id}:v1"
            ),
            restored_by=released_reservation_id,
        )

    async def _follow_up(
        self, source: FollowUpSource, *, dedupe_key: str, restored_by: UUID | None
    ) -> None:
        days = source.follow_up_after_days
        if source.attended_at is None or days is None or source.has_later_reservation:
            return
        due_at = source.attended_at + timedelta(days=days)
        context = notice_render_context(source.notice)
        for key in ("revision", "start_at", "end_at"):
            del context[key]
        snapshot = source.notice.snapshot
        org = snapshot.organization_id
        visit = snapshot.reservation_id
        async with tenant_transaction(self._session_factory, org) as session:
            if await _dedupe_key_exists(session, org, dedupe_key):
                return
            # Original and restored generations never coexist live for one visit.
            if await _live_recall_exists(session, org, visit):
                return
            channel_policy = await notice_channel_policy(
                session,
                organization_id=org,
                purpose="follow_up_due",
                service_policy=snapshot.notification_plan.channel_policy,
            )
            if channel_policy is None:
                return
            try:
                await validate_recipient_and_contact_point(
                    session,
                    organization_id=org,
                    recipient_party_id=snapshot.subject_party_id,
                    contact_point_id=None,
                )
            except RecipientNotFound:
                return  # an inactive patient is not contacted
            # The recall is a step of the scheduler (N1): fired at the due instant (a
            # restored recall already due fires now), re-checked against Booking's
            # "return visit pending" definition, then spread 0-60 min (anti-ban).
            await _SCHEDULER.open_occurrence(
                session,
                OccurrenceRequest(
                    organization_id=org,
                    program_key=FOLLOW_UP_PROGRAM,
                    source_kind=FOLLOW_UP_SOURCE_KIND,
                    source_id=visit,
                    generation="original" if restored_by is None else f"restored:{restored_by}",
                    anchor_at=source.attended_at,
                    timezone=_zone(context.get("timezone")),
                    recipient_party_id=snapshot.subject_party_id,
                    steps=(
                        ProgramStep(
                            "follow_up_due",
                            offset_days=days,
                            catch_up=True,
                            open_ended=True,
                            dispatch_spread=FOLLOW_UP_SPREAD,
                            dedupe_key=dedupe_key,
                        ),
                    ),
                    task_source_kind="Reservation",
                    task_dedupe_prefix="follow-up-step",
                    render_context={
                        **context,
                        "last_visit_at": source.attended_at.isoformat(),
                        "follow_up_after_days": days,
                        "due_at": due_at.isoformat(),
                        "restored": restored_by is not None,
                    },
                    task_source_id=visit,
                    task_not_before=True,
                    channel_policy=channel_policy,
                ),
            )

    async def withdraw_superseded_follow_ups(self, notice: ReservationNotice) -> None:
        """Cancel the subject's pending recalls of this Offering that now have a pending
        return visit.

        The candidate recalls are locked, then each is withdrawn only when Booking's
        shared definition says its visit has a later confirmed non-no-show Reservation.
        A retried or replayed lifecycle fact of an earlier, no-show or otherwise
        non-returning Reservation therefore never withdraws a recall that is still due.
        """

        snapshot = notice.snapshot
        if snapshot.status != "confirmed":
            return
        async with tenant_transaction(self._session_factory, snapshot.organization_id) as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT id, source_id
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
            stale: list[UUID] = []
            for task_id, visit_reservation_id in rows:
                if (
                    visit_reservation_id is not None
                    and await self._follow_up_guard.return_visit_pending(
                        session,
                        organization_id=snapshot.organization_id,
                        visit_reservation_id=cast(UUID, visit_reservation_id),
                    )
                ):
                    stale.append(cast(UUID, task_id))
            await cancel_pending_tasks(session, snapshot.organization_id, tuple(stale))
            # Recalls not yet fired are active scheduler occurrences: stop them the same
            # way (planned step and its fire action cancelled).
            visits = (
                await session.execute(
                    text(
                        """
                        SELECT source_id FROM request_engine.notification_occurrences
                        WHERE organization_id = :organization_id
                          AND source_kind = :kind AND status = 'active'
                          AND recipient_party_id = :subject_party_id
                          AND render_context->>'offering_id' = :offering_id
                          AND source_id <> :reservation_id
                        ORDER BY source_id
                        """
                    ),
                    {
                        "organization_id": snapshot.organization_id,
                        "kind": FOLLOW_UP_SOURCE_KIND,
                        "subject_party_id": snapshot.subject_party_id,
                        "offering_id": str(notice.context.offering_id),
                        "reservation_id": snapshot.reservation_id,
                    },
                )
            ).all()
            for (visit_reservation_id,) in visits:
                if await self._follow_up_guard.return_visit_pending(
                    session,
                    organization_id=snapshot.organization_id,
                    visit_reservation_id=cast(UUID, visit_reservation_id),
                ):
                    await _SCHEDULER.stop_occurrences(
                        session,
                        organization_id=snapshot.organization_id,
                        source_kind=FOLLOW_UP_SOURCE_KIND,
                        source_id=cast(UUID, visit_reservation_id),
                        reason="follow_up_superseded",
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
        spread: timedelta,
        after_start: bool = False,
        default_policy: dict[str, object] | None = None,
    ) -> None:
        """``after_start``: the notice is about an appointment that already began (the
        no-show offer); every other notice is useless once it starts. ``default_policy``
        replaces the service's channel policy when no organization row exists."""

        snapshot = notice.snapshot
        async with tenant_transaction(self._session_factory, snapshot.organization_id) as session:
            db_now = cast(
                datetime,
                (await session.execute(text("SELECT clock_timestamp()"))).scalar_one(),
            )
            if not after_start and snapshot.start_at <= db_now:
                return
            if expires_at is not None and expires_at <= db_now:
                return
            if await _dedupe_key_exists(session, snapshot.organization_id, dedupe_key):
                return
            channel_policy = await notice_channel_policy(
                session,
                organization_id=snapshot.organization_id,
                purpose=purpose,
                service_policy=(
                    default_policy
                    if default_policy is not None
                    else snapshot.notification_plan.channel_policy
                ),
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
            except (RecipientNotFound, CommunicationDedupeConflict, ChannelPurposeDisabled):
                # An inactive patient is not contacted; a concurrent replay with a newer
                # snapshot already recorded this notice generation; the purpose was
                # switched off after the policy read above (create nothing).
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
                # Anti-ban: a deterministic per-task offset after the planned instant,
                # never reaching expires_at (the appointment start for these notices).
                execute_at=spread_later(
                    max(not_before, db_now) if not_before is not None else db_now,
                    task.id,
                    spread,
                    deadlines=(expires_at,),
                ),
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


async def _live_recall_exists(
    session: AsyncSession, organization_id: UUID, visit_reservation_id: UUID
) -> bool:
    """Serialize restores of one visit and report any non-cancelled recall of it.

    Two released Reservations of the same visit can be processed concurrently; the
    transaction-scoped advisory lock makes the second restore see the first one's
    committed task, so at most one live recall exists per visit.
    """

    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
        {"identity": f"communications:follow-up:{organization_id}:{visit_reservation_id}"},
    )
    return cast(
        bool,
        (
            await session.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM request_engine.communication_tasks "
                    "WHERE organization_id = :organization_id AND purpose = 'follow_up_due' "
                    "AND source_kind = 'Reservation' AND source_id = :visit_reservation_id "
                    "AND status <> 'cancelled') OR EXISTS (SELECT 1 FROM "
                    "request_engine.notification_occurrences WHERE organization_id = "
                    ":organization_id AND source_kind = 'ReservationFollowUp' "
                    "AND source_id = :visit_reservation_id AND status = 'active')"
                ),
                {"organization_id": organization_id, "visit_reservation_id": visit_reservation_id},
            )
        ).scalar_one(),
    )
