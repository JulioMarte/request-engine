import json
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.communications.adapters.db.dispatch_actions import (
    DISPATCH_ACTION_TYPE,
    DISPATCH_ACTION_VERSION,
)
from request_engine.modules.communications.adapters.db.organization_channel_policy_reader import (
    ensure_purpose_enabled,
    read_purpose_row,
)
from request_engine.modules.communications.adapters.db.quiet_hours_store import (
    current_quiet_hours,
)
from request_engine.modules.communications.domain.delivery_policy import (
    patient_transactional_channel_policy,
)
from request_engine.modules.communications.domain.quiet_hours import (
    QuietWindow,
    valid_timezone,
    window_end_if_inside,
)
from request_engine.platform.scheduling.store import schedule_action


class PostgresSlotOfferNotificationIntent:
    """Communications-owned persistence adapter for queue notification intent."""

    async def slot_offer_notifications_enabled(
        self,
        transaction: object,
        *,
        organization_id: UUID,
    ) -> bool:
        row = await read_purpose_row(
            _session(transaction),
            organization_id=organization_id,
            purpose="slot_offer_available",
        )
        return row is None or row["enabled"] is True

    async def slot_offer_quiet_window_end(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        timezone: str | None,
        at: datetime,
    ) -> datetime | None:
        """Same clock as the dispatch-time rule: the slot's timezone, else the one the
        organization configured for its quiet hours; none known -> never guessed."""

        setting = await current_quiet_hours(_session(transaction), organization_id)
        if not setting.enabled:
            return None
        zone = timezone if timezone is not None and valid_timezone(timezone) else None
        if zone is None and setting.timezone is not None and valid_timezone(setting.timezone):
            zone = setting.timezone
        if zone is None:
            return None
        return window_end_if_inside(at, QuietWindow(setting.local_start, setting.local_end), zone)

    async def create_slot_offer_notification(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        recipient_party_id: UUID,
        slot_offer_id: UUID,
        slot_opportunity_id: UUID,
        start_at: datetime,
        end_at: datetime,
        expires_at: datetime,
        timezone: str | None = None,
    ) -> UUID:
        session = _session(transaction)
        await ensure_purpose_enabled(
            session,
            organization_id=organization_id,
            purpose="slot_offer_available",
        )
        dedupe_key = f"slot-offer:{slot_offer_id}:available:v1"
        policy_json = json.dumps(patient_transactional_channel_policy(), separators=(",", ":"))
        render_context = {
            "slot_offer_id": str(slot_offer_id),
            "slot_opportunity_id": str(slot_opportunity_id),
            "start_at": start_at.isoformat(),
            "end_at": end_at.isoformat(),
            "expires_at": expires_at.isoformat(),
        }
        if timezone is not None:
            # The slot's local clock, so the dispatch-time quiet-hours rule (``expire``)
            # judges the send by the same window Queue used to issue the offer.
            render_context["timezone"] = timezone
        task_id = (
            await session.execute(
                text(
                    """
                    INSERT INTO request_engine.communication_tasks (
                        organization_id,
                        recipient_party_id,
                        purpose,
                        source_kind,
                        source_id,
                        channel_policy,
                        template_key,
                        template_version,
                        render_context,
                        dedupe_key,
                        expires_at
                    ) VALUES (
                        :organization_id,
                        :recipient_party_id,
                        'slot_offer_available',
                        'SlotOffer',
                        :slot_offer_id,
                        CAST(:channel_policy AS jsonb),
                        'slot_offer_available',
                        1,
                        CAST(:render_context AS jsonb),
                        :dedupe_key,
                        :expires_at
                    )
                    ON CONFLICT (organization_id, dedupe_key)
                    WHERE dedupe_key IS NOT NULL
                    DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "organization_id": organization_id,
                    "recipient_party_id": recipient_party_id,
                    "slot_offer_id": slot_offer_id,
                    "channel_policy": policy_json,
                    "render_context": json.dumps(
                        render_context, sort_keys=True, separators=(",", ":")
                    ),
                    "dedupe_key": dedupe_key,
                    "expires_at": expires_at,
                },
            )
        ).scalar_one_or_none()
        if task_id is not None:
            # Like every other notice intent: the dispatch work is scheduled in the same
            # transaction as the task (round-3 audit 2026-12-01: without it the offer held
            # the time 30 minutes and nobody was ever told).
            await schedule_action(
                session,
                organization_id=organization_id,
                owner_module="communications",
                action_type=DISPATCH_ACTION_TYPE,
                action_version=DISPATCH_ACTION_VERSION,
                subject_kind="CommunicationTask",
                subject_id=cast(UUID, task_id),
                dedupe_key=f"communications:dispatch:{task_id}:v1",
                execute_at=cast(
                    datetime,
                    (await session.execute(text("SELECT clock_timestamp()"))).scalar_one(),
                ),
                payload={"communication_task_id": str(task_id)},
                max_attempts=8,
            )
            return cast(UUID, task_id)

        existing = (
            await session.execute(
                text(
                    """
                    SELECT id
                    FROM request_engine.communication_tasks
                    WHERE organization_id = :organization_id
                      AND dedupe_key = :dedupe_key
                    FOR UPDATE
                    """
                ),
                {"organization_id": organization_id, "dedupe_key": dedupe_key},
            )
        ).scalar_one()
        return cast(UUID, existing)

    async def cancel_slot_offer_notification(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        slot_offer_id: UUID,
    ) -> None:
        session = _session(transaction)
        await session.execute(
            text(
                """
                UPDATE request_engine.communication_tasks
                SET status = 'cancelled',
                    revision = revision + 1,
                    updated_at = clock_timestamp()
                WHERE organization_id = :organization_id
                  AND source_kind = 'SlotOffer'
                  AND source_id = :slot_offer_id
                  AND purpose = 'slot_offer_available'
                  AND status = 'pending'
                """
            ),
            {"organization_id": organization_id, "slot_offer_id": slot_offer_id},
        )


def _session(transaction: object) -> AsyncSession:
    if not isinstance(transaction, AsyncSession):
        raise TypeError("slot-offer notification transaction must be an AsyncSession")
    return transaction
