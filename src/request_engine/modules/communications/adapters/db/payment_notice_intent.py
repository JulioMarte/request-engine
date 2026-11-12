"""Payment reminders as CommunicationTasks (design cobros §5).

One task per Receivables notice (``source_kind = 'ReceivableNotice'``, dedupe key
``receivable-notice:{notice_id}:v1``), so a retried send step finds the same task.
Purposes ``payment_due_soon``, ``payment_due_today`` and ``payment_overdue`` are
organization-channel purposes: an organization row may order channels or switch one
off (then nothing is created); otherwise every verified contact point is eligible.
Quiet hours apply at dispatch like every patient purpose. Channels writes the text.
"""

from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text

from request_engine.modules.communications.adapters.db.patient_notice_intent import (
    notice_channel_policy,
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
from request_engine.modules.communications.contracts.payment_notices import (
    PAYMENT_NOTICE_SOURCE_KIND,
    PaymentNoticeRequest,
)
from request_engine.modules.communications.domain.errors import ChannelPurposeDisabled
from request_engine.modules.communications.domain.purpose_catalog import BILLING_PURPOSE_KEYS
from request_engine.modules.communications.domain.send_spreading import spread_later
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.scheduling.store import schedule_action

PAYMENT_PURPOSES = BILLING_PURPOSE_KEYS
# Many reminders share one planned minute (09:00): spread them over 10 minutes.
_DISPATCH_SPREAD = timedelta(minutes=10)


class PostgresPaymentNoticeIntent:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def create_payment_notice(self, request: PaymentNoticeRequest) -> UUID | None:
        if request.purpose not in PAYMENT_PURPOSES:
            raise ValueError(f"not a payment notice purpose: {request.purpose}")
        org = request.organization_id
        dedupe_key = f"receivable-notice:{request.notice_id}:v1"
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
            if request.expires_at <= db_now:
                return None
            channel_policy = await notice_channel_policy(
                session, organization_id=org, purpose=request.purpose, service_policy={}
            )
            if channel_policy is None:
                return None
            try:
                await validate_recipient_and_contact_point(
                    session,
                    organization_id=org,
                    recipient_party_id=request.recipient_party_id,
                    contact_point_id=None,
                )
                task, _ = await insert_or_reuse_communication_task(
                    session,
                    CommunicationTaskIntent(
                        organization_id=org,
                        recipient_party_id=request.recipient_party_id,
                        contact_point_id=None,
                        purpose=request.purpose,
                        source_kind=PAYMENT_NOTICE_SOURCE_KIND,
                        source_id=request.notice_id,
                        channel_policy=channel_policy,
                        template_key=request.purpose,
                        template_version=1,
                        render_context=request.render_context,
                        dedupe_key=dedupe_key,
                        not_before=None,
                        expires_at=request.expires_at,
                    ),
                )
            except (RecipientNotFound, CommunicationDedupeConflict, ChannelPurposeDisabled):
                return None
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
                    db_now, task.id, _DISPATCH_SPREAD, deadlines=(request.expires_at,)
                ),
                payload={"communication_task_id": str(task.id)},
                max_attempts=8,
            )
            return task.id

    async def withdraw_payment_notices(
        self, organization_id: UUID, notice_ids: tuple[UUID, ...]
    ) -> int:
        if not notice_ids:
            return 0
        async with tenant_transaction(self._session_factory, organization_id) as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT id FROM request_engine.communication_tasks
                        WHERE organization_id = :org AND source_kind = :kind
                          AND source_id = ANY(CAST(:ids AS uuid[]))
                          AND status = 'pending'
                        ORDER BY id FOR UPDATE
                        """
                    ),
                    {
                        "org": organization_id,
                        "kind": PAYMENT_NOTICE_SOURCE_KIND,
                        "ids": [str(value) for value in notice_ids],
                    },
                )
            ).all()
            task_ids = tuple(cast(UUID, row[0]) for row in rows)
            await cancel_pending_tasks(session, organization_id, task_ids)
            return len(task_ids)
