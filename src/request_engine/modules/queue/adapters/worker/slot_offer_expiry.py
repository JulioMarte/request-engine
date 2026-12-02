from typing import Protocol
from uuid import UUID

from request_engine.modules.queue.adapters.db.slot_offer_quiet_hours import (
    OFFER_AFTER_QUIET_HOURS_ACTION_TYPE,
    OFFER_AFTER_QUIET_HOURS_ACTION_VERSION,
)
from request_engine.modules.queue.application.commands.expire_slot_offer import (
    ExpireSlotOfferCommand,
    ExpireSlotOfferExecutor,
    expire_slot_offer,
)
from request_engine.modules.queue.application.commands.offer_slot_after_quiet_hours import (
    OfferSlotAfterQuietHoursCommand,
    OfferSlotAfterQuietHoursExecutor,
    offer_slot_after_quiet_hours,
)
from request_engine.modules.queue.contracts.waitlist import SlotOffer, SlotOfferResolution
from request_engine.platform.scheduling.postgres import ScheduledActionLease
from request_engine.platform.worker.runtime import PermanentWorkError

SLOT_OFFER_EXPIRY_ACTION_TYPE = "waitlist.expire_slot_offer"
SLOT_OFFER_EXPIRY_ACTION_VERSION = 1


class SlotOfferExecutor(ExpireSlotOfferExecutor, OfferSlotAfterQuietHoursExecutor, Protocol):
    """The Queue slot-offer commands the waitlist ScheduledActions run."""


class SlotOfferExpiryScheduledHandler:
    """Translate fenced ScheduledAction leases into the semantic waitlist commands: the
    offer expiry and the offer deferred past the patient quiet hours."""

    def __init__(self, executor: SlotOfferExecutor) -> None:
        self._executor = executor

    async def handle(self, lease: ScheduledActionLease) -> SlotOfferResolution:
        if lease.owner_module != "queue":
            raise PermanentWorkError("unsupported_queue_scheduled_action")
        if (
            lease.action_type != SLOT_OFFER_EXPIRY_ACTION_TYPE
            or lease.action_version != SLOT_OFFER_EXPIRY_ACTION_VERSION
        ):
            raise PermanentWorkError("unsupported_queue_scheduled_action")
        raw_offer_id = lease.payload.get("slot_offer_id")
        raw_revision = lease.payload.get("expected_revision")
        raw_principal_id = lease.payload.get("principal_id")
        if not isinstance(raw_offer_id, str) or not isinstance(raw_principal_id, str):
            raise PermanentWorkError("slot_offer_expiry_payload_invalid")
        if not isinstance(raw_revision, int) or raw_revision <= 0:
            raise PermanentWorkError("slot_offer_expiry_payload_invalid")
        try:
            slot_offer_id = UUID(raw_offer_id)
            principal_id = UUID(raw_principal_id)
        except ValueError as exc:
            raise PermanentWorkError("slot_offer_expiry_payload_invalid") from exc

        return await expire_slot_offer(
            self._executor,
            ExpireSlotOfferCommand(
                organization_id=lease.organization_id,
                principal_id=principal_id,
                slot_offer_id=slot_offer_id,
                expected_revision=raw_revision,
                idempotency_key=f"scheduled-action:{lease.id}",
                scheduled_action_id=lease.id,
                scheduled_action_claim_token=lease.claim_token,
            ),
        )

    async def handle_offer_after_quiet_hours(self, lease: ScheduledActionLease) -> SlotOffer | None:
        if (
            lease.owner_module != "queue"
            or lease.action_type != OFFER_AFTER_QUIET_HOURS_ACTION_TYPE
            or lease.action_version != OFFER_AFTER_QUIET_HOURS_ACTION_VERSION
        ):
            raise PermanentWorkError("unsupported_queue_scheduled_action")
        raw_opportunity_id = lease.payload.get("slot_opportunity_id")
        raw_principal_id = lease.payload.get("principal_id")
        raw_window = lease.payload.get("offer_window_seconds")
        if not isinstance(raw_opportunity_id, str) or not isinstance(raw_principal_id, str):
            raise PermanentWorkError("slot_offer_quiet_hours_payload_invalid")
        if not isinstance(raw_window, int) or isinstance(raw_window, bool) or raw_window <= 0:
            raise PermanentWorkError("slot_offer_quiet_hours_payload_invalid")
        try:
            opportunity_id = UUID(raw_opportunity_id)
            principal_id = UUID(raw_principal_id)
        except ValueError as exc:
            raise PermanentWorkError("slot_offer_quiet_hours_payload_invalid") from exc

        return await offer_slot_after_quiet_hours(
            self._executor,
            OfferSlotAfterQuietHoursCommand(
                organization_id=lease.organization_id,
                principal_id=principal_id,
                slot_opportunity_id=opportunity_id,
                offer_window_seconds=raw_window,
                idempotency_key=f"scheduled-action:{lease.id}",
                scheduled_action_id=lease.id,
                scheduled_action_claim_token=lease.claim_token,
            ),
        )
