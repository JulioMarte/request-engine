from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.communications.adapters.db.task_store import (
    CommunicationTaskIntent,
    insert_or_reuse_communication_task,
)
from request_engine.modules.communications.domain.delivery_policy import ChannelPolicyPurpose
from request_engine.platform.outbox.postgres import append_outbox
from request_engine.platform.scheduling.store import schedule_action

TEMPLATE_KEY = "third_party_consent.request"


class PostgresThirdPartyConsentNotificationIntent:
    """Communications-owned holder message for the Requests consent envelope.

    Runs inside the caller's transaction: the envelope and the message intent
    commit or roll back together. The task is pinned to the holder's
    possession-verified WhatsApp contact point and to WhatsApp only.
    """

    async def create_third_party_consent_notification(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        consent_request_id: UUID,
        holder_party_id: UUID,
        holder_contact_point_id: UUID,
        render_context: dict[str, object],
        expires_at: datetime,
    ) -> UUID:
        session = _session(transaction)
        task, created = await insert_or_reuse_communication_task(
            session,
            CommunicationTaskIntent(
                organization_id=organization_id,
                recipient_party_id=holder_party_id,
                contact_point_id=holder_contact_point_id,
                purpose=ChannelPolicyPurpose.THIRD_PARTY_CONSENT.value,
                source_kind="ThirdPartyConsentRequest",
                source_id=consent_request_id,
                channel_policy={"channels": ["whatsapp"]},
                template_key=TEMPLATE_KEY,
                template_version=1,
                render_context=render_context,
                dedupe_key=f"third-party-consent:{consent_request_id}:request:v1",
                not_before=None,
                expires_at=expires_at,
            ),
        )
        if created:
            await schedule_action(
                session,
                organization_id=organization_id,
                owner_module="communications",
                action_type="dispatch_task",
                action_version=1,
                subject_kind="CommunicationTask",
                subject_id=task.id,
                dedupe_key=f"communications:dispatch:{task.id}:v1",
                execute_at=(await session.execute(text("SELECT clock_timestamp()"))).scalar_one(),
                payload={"communication_task_id": str(task.id)},
                max_attempts=8,
            )
            await append_outbox(
                session,
                organization_id=organization_id,
                event_type="communication.task_created.v1",
                aggregate_kind="CommunicationTask",
                aggregate_id=task.id,
                payload={
                    "communication_task_id": str(task.id),
                    "recipient_party_id": str(holder_party_id),
                    "purpose": task.purpose,
                    "not_before": None,
                    "expires_at": expires_at.isoformat(),
                },
            )
        return task.id


def _session(transaction: object) -> AsyncSession:
    if not isinstance(transaction, AsyncSession):
        raise TypeError("third-party consent transaction must be an AsyncSession")
    return transaction
