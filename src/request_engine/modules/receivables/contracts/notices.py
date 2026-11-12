"""Payment reminders: Receivables decides what is due, Communications schedules (N1).

Current path (migration 0039): the receivable's reminder plan is one Communications
notification occurrence (program ``receivables.payment_reminders``, subject
``Receivable`` + receivable id, generation = receivable revision) opened and stopped in
the receivable's own transaction; each step re-checks the receivable through the
``SubjectDueCheck`` Receivables registers for ``Receivable``
(``adapters/db/receivable_due_check.py``). Task identity is unchanged: source
``ReceivableNotice`` + step id, dedupe ``receivable-notice:{step_id}:v1``.

Legacy drain (notices planned before 0039, expand/migrate/contract):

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

PAYMENT_PROGRAM_KEY = "receivables.payment_reminders"
RECEIVABLE_SOURCE_KIND = "Receivable"
PAYMENT_NOTICE_SOURCE_KIND = "ReceivableNotice"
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
