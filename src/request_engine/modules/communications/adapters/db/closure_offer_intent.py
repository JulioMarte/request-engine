"""The closure offer notice (T4), the WhatsApp warning probe and the night hours.

The notice is a ``reservation_changed`` task with template
``reservation_changed.closure_offer`` and the held times in ``render_context``; its
dedupe key is per closure run and appointment, so a retried send step never writes a
second one. Booking already paced the send step (60-120 s apart); the dispatch itself
only gets a small spread.

The probe answers whether any WhatsApp delivery of the organization reported a number
warning since an instant (``apps/channels`` reports ``whatsapp_warning`` for WhatsApp
errors 463/475 and ``whatsapp_paused`` for the sends it refused afterwards).
"""

from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text

from request_engine.modules.booking.contracts.closure_offers import (
    ClosureOfferNoticeRequest,
    NightHours,
)
from request_engine.modules.booking.contracts.patient_notices import ReservationNotice
from request_engine.modules.communications.adapters.db.organization_channel_policy_reader import (
    notice_channel_policy,
)
from request_engine.modules.communications.adapters.db.patient_notice_intent import (
    notice_render_context,
)
from request_engine.modules.communications.adapters.db.quiet_hours_store import (
    current_quiet_hours,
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
from request_engine.modules.communications.domain.errors import ChannelPurposeDisabled
from request_engine.modules.communications.domain.send_spreading import spread_later
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.scheduling.store import schedule_action

CLOSURE_OFFER_TEMPLATE = "reservation_changed.closure_offer"
WARNING_CODES = ("whatsapp_warning", "whatsapp_paused")
_DISPATCH_SPREAD = timedelta(seconds=15)


class PostgresClosureOfferNoticeIntent:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def notify_closure_offer(
        self, notice: ReservationNotice, request: ClosureOfferNoticeRequest
    ) -> UUID | None:
        snapshot = notice.snapshot
        org = snapshot.organization_id
        dedupe_key = f"reservation:{snapshot.reservation_id}:closure-offer:{request.run_id}:v1"
        async with tenant_transaction(self._session_factory, org) as session:
            existing = (
                await session.execute(
                    text(
                        "SELECT id FROM request_engine.communication_tasks "
                        "WHERE organization_id = :org AND dedupe_key = :key"
                    ),
                    {"org": org, "key": dedupe_key},
                )
            ).scalar_one_or_none()
            if existing is not None:
                return cast(UUID, existing)
            db_now = cast(
                datetime, (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
            )
            if snapshot.status != "confirmed" or snapshot.start_at <= db_now:
                return None
            channel_policy = await notice_channel_policy(
                session,
                organization_id=org,
                purpose="reservation_changed",
                service_policy=snapshot.notification_plan.channel_policy,
            )
            if channel_policy is None:
                return None
            # One notice per closure and appointment: the generic «we closed that day»
            # notice of the same closure for this patient, if still pending, is withdrawn.
            pending = (
                await session.execute(
                    text(
                        """
                        SELECT id FROM request_engine.communication_tasks
                        WHERE organization_id = :org AND recipient_party_id = :subject
                          AND status = 'pending'
                          AND template_key = 'reservation_changed.day_closed'
                          AND render_context->>'closure_id' = :closure
                        ORDER BY id FOR UPDATE
                        """
                    ),
                    {
                        "org": org,
                        "subject": snapshot.subject_party_id,
                        "closure": str(request.closure_id),
                    },
                )
            ).all()
            await cancel_pending_tasks(session, org, tuple(cast(UUID, row[0]) for row in pending))
            expires_at = (
                request.holds_expire_at
                if request.alternatives and request.holds_expire_at is not None
                else snapshot.start_at
            )
            try:
                await validate_recipient_and_contact_point(
                    session,
                    organization_id=org,
                    recipient_party_id=snapshot.subject_party_id,
                    contact_point_id=None,
                )
                task, created = await insert_or_reuse_communication_task(
                    session,
                    CommunicationTaskIntent(
                        organization_id=org,
                        recipient_party_id=snapshot.subject_party_id,
                        contact_point_id=None,
                        purpose="reservation_changed",
                        source_kind="Reservation",
                        source_id=snapshot.reservation_id,
                        channel_policy=channel_policy,
                        template_key=CLOSURE_OFFER_TEMPLATE,
                        template_version=1,
                        render_context={
                            **notice_render_context(notice),
                            "reason": "closure_offer",
                            "expected_revision": snapshot.revision,
                            "patient_reason": request.patient_reason,
                            "closure_id": str(request.closure_id),
                            "closure_start_at": request.closure_start_at.isoformat(),
                            "closure_end_at": request.closure_end_at.isoformat(),
                            "closure_offer_item_id": str(request.item_id),
                            "alternatives": [
                                {
                                    "slot": item.ordinal,
                                    "start_at": item.start_at.isoformat(),
                                    "end_at": item.end_at.isoformat(),
                                }
                                for item in request.alternatives
                            ],
                            "holds_expire_at": (
                                request.holds_expire_at.isoformat()
                                if request.holds_expire_at
                                else None
                            ),
                            "answer_due_at": (
                                request.answer_due_at.isoformat() if request.answer_due_at else None
                            ),
                        },
                        dedupe_key=dedupe_key,
                        not_before=None,
                        expires_at=expires_at,
                    ),
                )
            except (RecipientNotFound, CommunicationDedupeConflict, ChannelPurposeDisabled):
                return None
            if created:
                await schedule_action(
                    session,
                    organization_id=org,
                    owner_module="communications",
                    action_type="dispatch_task",
                    action_version=1,
                    subject_kind="CommunicationTask",
                    subject_id=task.id,
                    dedupe_key=f"communications:dispatch:{task.id}:v1",
                    execute_at=spread_later(
                        db_now, task.id, _DISPATCH_SPREAD, deadlines=(expires_at,)
                    ),
                    payload={"communication_task_id": str(task.id)},
                    max_attempts=8,
                )
            return task.id


class PostgresQuietHoursNight:
    """Booking's ``NightHoursSource``: the organization's quiet hours (the enabled
    21:00-07:00 default when it never configured them; None when it turned them off)."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def night_hours(self, organization_id: UUID) -> NightHours | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            setting = await current_quiet_hours(session, organization_id)
        if not setting.enabled:
            return None
        return NightHours(
            start=setting.local_start, end=setting.local_end, timezone=setting.timezone
        )


class PostgresWhatsAppWarningProbe:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def whatsapp_warning_since(self, organization_id: UUID, since: datetime) -> bool:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            return bool(
                (
                    await session.execute(
                        text(
                            """
                            SELECT EXISTS (
                                SELECT 1 FROM request_engine.communication_deliveries
                                WHERE organization_id = :org AND channel = 'whatsapp'
                                  AND started_at >= :since
                                  AND result_data->>'error_code' = ANY(CAST(:codes AS text[]))
                            )
                            """
                        ),
                        {"org": organization_id, "since": since, "codes": list(WARNING_CODES)},
                    )
                ).scalar_one()
            )
