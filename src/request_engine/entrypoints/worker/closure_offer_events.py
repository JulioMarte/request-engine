"""Worker composition for closure offers (T4): Booking holds, Communications notifies.

* ScheduledActions ``booking/closure_offer.send`` (paced, one per appointment, nearest
  first), ``closure_offer.answer_due`` and ``closure_offer.holds_expire``;
* Outbox ``communication.task_completed.v1`` / ``communication.task_failed.v1``: the
  delivery fact of an offer notice (a failed one puts the patient on the call list).

The send step never holds a Booking lock while Communications writes the notice: Booking
commits the holds first, then the notice task is created, then its id is recorded. A
retry finds the item already offered and only re-writes the (deduplicated) notice.
"""

from dataclasses import dataclass
from uuid import UUID

from request_engine.entrypoints.worker.outbox_runtime import OutboxEvent, OutboxInternalHandler
from request_engine.modules.booking.contracts.closure_offers import (
    CLOSURE_OFFER_ACTION_VERSION,
    CLOSURE_OFFER_ANSWER_DUE_ACTION,
    CLOSURE_OFFER_HOLDS_EXPIRE_ACTION,
    CLOSURE_OFFER_SEND_ACTION,
    ClosureOfferWork,
)
from request_engine.modules.booking.contracts.patient_notices import ReservationNoticeReader
from request_engine.modules.communications.contracts.patient_notices import (
    ClosureOfferNoticePort,
)
from request_engine.platform.scheduling.postgres import ScheduledActionLease
from request_engine.platform.worker.runtime import PermanentWorkError

CLOSURE_OFFER_ACTIONS = (
    CLOSURE_OFFER_SEND_ACTION,
    CLOSURE_OFFER_ANSWER_DUE_ACTION,
    CLOSURE_OFFER_HOLDS_EXPIRE_ACTION,
)
TASK_EVENTS = ("communication.task_completed.v1", "communication.task_failed.v1")


@dataclass(frozen=True, slots=True)
class ClosureOfferComposition:
    work: ClosureOfferWork
    reader: ReservationNoticeReader
    notices: ClosureOfferNoticePort


class ClosureOfferScheduledHandler:
    def __init__(self, composition: ClosureOfferComposition) -> None:
        self._c = composition

    async def handle(self, lease: ScheduledActionLease) -> None:
        if (
            lease.owner_module != "booking"
            or lease.action_type not in CLOSURE_OFFER_ACTIONS
            or lease.action_version != CLOSURE_OFFER_ACTION_VERSION
        ):
            raise PermanentWorkError("unsupported_closure_offer_action")
        item_id = _uuid(lease.payload.get("item_id"))
        org = lease.organization_id
        if lease.action_type == CLOSURE_OFFER_ANSWER_DUE_ACTION:
            await self._c.work.answer_due(org, item_id)
            return
        if lease.action_type == CLOSURE_OFFER_HOLDS_EXPIRE_ACTION:
            await self._c.work.holds_expire(org, item_id)
            return
        request = await self._c.work.prepare_send(org, item_id)
        if request is None:
            return
        notice = await self._c.reader.get_notice(org, request.reservation_id)
        task_id = (
            await self._c.notices.notify_closure_offer(notice, request)
            if notice is not None
            else None
        )
        await self._c.work.record_notice(org, item_id, task_id)


class ClosureOfferDeliveryHandler:
    def __init__(self, work: ClosureOfferWork) -> None:
        self._work = work

    async def handle(self, event: OutboxEvent) -> None:
        if event.event_type not in TASK_EVENTS or event.aggregate_id is None:
            return
        await self._work.record_delivery(
            event.organization_id,
            event.aggregate_id,
            delivered=event.event_type == "communication.task_completed.v1",
        )

    def handlers(self) -> dict[str, OutboxInternalHandler]:
        return dict.fromkeys(TASK_EVENTS, self.handle)


def _uuid(value: object) -> UUID:
    if not isinstance(value, str):
        raise PermanentWorkError("closure_offer_payload_invalid")
    try:
        return UUID(value)
    except ValueError as exc:
        raise PermanentWorkError("closure_offer_payload_invalid") from exc
