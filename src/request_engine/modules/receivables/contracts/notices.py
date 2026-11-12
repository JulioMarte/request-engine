"""Payment reminder work the worker composes with Communications (no module imports the other).

* ScheduledAction ``receivables/payment_notice.send`` v1, payload
  ``{"notice_id", "plan_revision"}``: at the planned moment Receivables re-checks the
  receivable (still pending, same plan, Party resolved, not opted out, policy enabled) and
  returns what to tell; Communications writes the deduplicated task; Receivables records
  the task id. A retry finds the same task (dedupe key per notice).
* Outbox ``receivable.notices_withdrawn.v1``, payload ``{"notice_ids": [...]}``: emitted
  when a receivable is paid, cancelled, re-planned or its Party opts out; the worker asks
  Communications to cancel those notices' still-pending tasks.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

PAYMENT_NOTICE_SEND_ACTION = "payment_notice.send"
PAYMENT_NOTICE_ACTION_VERSION = 1
NOTICES_WITHDRAWN_EVENT = "receivable.notices_withdrawn.v1"


@dataclass(frozen=True, slots=True)
class PaymentNoticeDue:
    organization_id: UUID
    receivable_id: UUID
    notice_id: UUID
    recipient_party_id: UUID
    purpose: str
    render_context: dict[str, object]
    expires_at: datetime


class ReceivableNoticeWork(Protocol):
    async def prepare_send(
        self, organization_id: UUID, notice_id: UUID, plan_revision: int
    ) -> PaymentNoticeDue | None: ...

    async def record_notice(
        self, organization_id: UUID, notice_id: UUID, communication_task_id: UUID | None
    ) -> None: ...
