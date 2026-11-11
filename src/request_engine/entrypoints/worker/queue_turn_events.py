"""Queue turn notices: Queue says what is due, Communications creates it (design ``fila``).

* outbox: ``queue.entry_called.v1`` (also from operator select), ``queue.entry_arrived.v1``,
  ``queue.entry_joined.v1``, ``queue.entry_checked_in.v1`` and
  ``queue.entry_cancelled.v1`` re-evaluate the whole queue (who is next, who is called,
  whose range moved);
* the worker's queue-day stream calls ``notify_queue`` every minute for the notices that
  depend on time.

Replays are safe: Communications dedupes per turn and purpose and enforces the per-turn
cap under a per-turn lock; the range a notice tells is logged only once its task exists.
"""

from typing import Protocol
from uuid import UUID

from request_engine.entrypoints.worker.outbox_runtime import OutboxEvent, OutboxInternalHandler
from request_engine.modules.communications.contracts.turn_notices import (
    TurnNoticeIntent,
    TurnNoticeRequest,
)
from request_engine.modules.queue.contracts.turn_notices import CAPPED_TURN_NOTICES, TurnNotice
from request_engine.platform.worker.runtime import PermanentWorkError

QUEUE_TURN_EVENT_TYPES = frozenset(
    {
        "queue.entry_called.v1",
        "queue.entry_arrived.v1",
        "queue.entry_joined.v1",
        "queue.entry_checked_in.v1",
        "queue.entry_cancelled.v1",
        # F7g: the order or the set-aside turns changed (who is next, who is almost next).
        "queue.entry_placed.v1",
        "queue.entry_priority_set.v1",
        "queue.entry_recall_held.v1",
        "queue.entry_recall_released.v1",
        "queue.entry_returned.v1",
    }
)


class TurnNoticeSource(Protocol):
    async def due_notices(
        self, organization_id: UUID, queue_id: UUID
    ) -> tuple[TurnNotice, ...]: ...

    async def record_told(self, notice: TurnNotice) -> None: ...


class QueueTurnNoticeHandler:
    def __init__(self, source: TurnNoticeSource, intent: TurnNoticeIntent) -> None:
        self._source = source
        self._intent = intent

    async def notify_queue(self, organization_id: UUID, queue_id: UUID) -> int:
        created = 0
        for notice in await self._source.due_notices(organization_id, queue_id):
            if await self._intent.create_turn_notice(_request(notice)):
                created += 1
                await self._source.record_told(notice)
        return created

    async def handle(self, event: OutboxEvent) -> None:
        raw = event.payload.get("queue_id")
        if not isinstance(raw, str):
            raise PermanentWorkError("queue_turn_event_shape_invalid")
        try:
            queue_id = UUID(raw)
        except ValueError as exc:
            raise PermanentWorkError("queue_turn_event_shape_invalid") from exc
        await self.notify_queue(event.organization_id, queue_id)

    def handlers(self) -> dict[str, OutboxInternalHandler]:
        return dict.fromkeys(QUEUE_TURN_EVENT_TYPES, self.handle)


def _request(notice: TurnNotice) -> TurnNoticeRequest:
    return TurnNoticeRequest(
        organization_id=notice.organization_id,
        queue_entry_id=notice.queue_entry_id,
        recipient_party_id=notice.recipient_party_id,
        purpose=notice.purpose,
        max_per_purpose=notice.max_per_purpose,
        max_auto_per_turn=notice.max_auto_per_turn,
        counts_against_cap=notice.purpose in CAPPED_TURN_NOTICES,
        render_context=notice.render_context,
        expires_at=notice.expires_at,
        unless_sent=notice.unless_sent,
        dedupe_token=notice.dedupe_token,
    )
