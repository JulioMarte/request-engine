"""Communications dropped a waitlist offer's notice inside the quiet hours -> Queue
withdraws the offer (audit 2026-12-01).

``communication.notice_dropped_in_quiet_hours.v1`` with purpose ``slot_offer_available``
and source ``SlotOffer``: nobody was told, so the offer must not keep its hold through the
night. Queue cancels it and the quiet-hours rule issues the next offer (the same candidate
first) after the window. Other purposes are ignored here. Replays are safe: one
idempotency key per Outbox fact, and an offer no longer ``offered`` is left as it is.
"""

from uuid import UUID

from request_engine.entrypoints.worker.outbox_runtime import OutboxEvent, OutboxInternalHandler
from request_engine.modules.communications.contracts.patient_notices import (
    NOTICE_DROPPED_IN_QUIET_HOURS_EVENT,
)
from request_engine.modules.queue.contracts.unseen_slot_offer import (
    UnseenSlotOfferPort,
    WithdrawUnseenSlotOfferCommand,
)
from request_engine.platform.worker.runtime import PermanentWorkError

SLOT_OFFER_PURPOSE = "slot_offer_available"


class SlotOfferNoticeDroppedHandler:
    def __init__(self, executor: UnseenSlotOfferPort, *, worker_principal_id: UUID) -> None:
        self._executor = executor
        self._principal_id = worker_principal_id

    async def handle(self, event: OutboxEvent) -> None:
        if event.event_type != NOTICE_DROPPED_IN_QUIET_HOURS_EVENT:
            return
        if (
            event.payload.get("purpose") != SLOT_OFFER_PURPOSE
            or event.payload.get("source_kind") != "SlotOffer"
        ):
            return
        raw = event.payload.get("source_id")
        if not isinstance(raw, str):
            raise PermanentWorkError("slot_offer_notice_dropped_payload_invalid")
        try:
            slot_offer_id = UUID(raw)
        except ValueError as exc:
            raise PermanentWorkError("slot_offer_notice_dropped_payload_invalid") from exc
        await self._executor.withdraw_unseen_slot_offer(
            WithdrawUnseenSlotOfferCommand(
                organization_id=event.organization_id,
                principal_id=self._principal_id,
                slot_offer_id=slot_offer_id,
                idempotency_key=f"notice-dropped:{event.id}",
            ),
        )

    def handlers(self) -> dict[str, OutboxInternalHandler]:
        return {NOTICE_DROPPED_IN_QUIET_HOURS_EVENT: self.handle}
