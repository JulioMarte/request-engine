"""Worker composition for payment reminders: Receivables decides, Communications notifies.

* ScheduledAction ``receivables/payment_notice.send`` v1: Receivables re-checks and
  commits, then Communications writes the deduplicated task, then Receivables records it.
* Outbox ``receivable.notices_withdrawn.v1``: Communications cancels those notices'
  still-pending tasks (paid, cancelled, re-planned or opted out).
"""

from dataclasses import dataclass
from typing import cast
from uuid import UUID

from request_engine.entrypoints.worker.outbox_runtime import OutboxEvent, OutboxInternalHandler
from request_engine.modules.communications.contracts.payment_notices import (
    PaymentNoticePort,
    PaymentNoticeRequest,
)
from request_engine.modules.receivables.contracts.notices import (
    NOTICES_WITHDRAWN_EVENT,
    PAYMENT_NOTICE_ACTION_VERSION,
    PAYMENT_NOTICE_SEND_ACTION,
    ReceivableNoticeWork,
)
from request_engine.platform.scheduling.postgres import ScheduledActionLease
from request_engine.platform.worker.runtime import PermanentWorkError


@dataclass(frozen=True, slots=True)
class PaymentNoticeComposition:
    work: ReceivableNoticeWork
    notices: PaymentNoticePort


class PaymentNoticeScheduledHandler:
    def __init__(self, composition: PaymentNoticeComposition) -> None:
        self._c = composition

    async def handle(self, lease: ScheduledActionLease) -> None:
        if (
            lease.owner_module != "receivables"
            or lease.action_type != PAYMENT_NOTICE_SEND_ACTION
            or lease.action_version != PAYMENT_NOTICE_ACTION_VERSION
        ):
            raise PermanentWorkError("unsupported_payment_notice_action")
        notice_id = _uuid(lease.payload.get("notice_id"))
        plan_revision = lease.payload.get("plan_revision")
        if not isinstance(plan_revision, int) or isinstance(plan_revision, bool):
            raise PermanentWorkError("payment_notice_payload_invalid")
        org = lease.organization_id
        due = await self._c.work.prepare_send(org, notice_id, plan_revision)
        if due is None:
            return
        task_id = await self._c.notices.create_payment_notice(
            PaymentNoticeRequest(
                organization_id=due.organization_id,
                notice_id=due.notice_id,
                recipient_party_id=due.recipient_party_id,
                purpose=due.purpose,
                render_context=due.render_context,
                expires_at=due.expires_at,
            )
        )
        await self._c.work.record_notice(org, notice_id, task_id)


class PaymentNoticeWithdrawHandler:
    def __init__(self, notices: PaymentNoticePort) -> None:
        self._notices = notices

    async def handle(self, event: OutboxEvent) -> None:
        if event.event_type != NOTICES_WITHDRAWN_EVENT:
            return
        raw = event.payload.get("notice_ids")
        if not isinstance(raw, list):
            raise PermanentWorkError("payment_notice_payload_invalid")
        values = cast(list[object], raw)
        await self._notices.withdraw_payment_notices(
            event.organization_id, tuple(_uuid(value) for value in values)
        )

    def handlers(self) -> dict[str, OutboxInternalHandler]:
        return {NOTICES_WITHDRAWN_EVENT: self.handle}


def _uuid(value: object) -> UUID:
    if not isinstance(value, str):
        raise PermanentWorkError("payment_notice_payload_invalid")
    try:
        return UUID(value)
    except ValueError as exc:
        raise PermanentWorkError("payment_notice_payload_invalid") from exc
