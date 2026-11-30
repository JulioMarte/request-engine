"""Queue turn notices: Queue says what is due, Communications creates it (design ``fila``).

* outbox: ``queue.entry_called.v1`` (also from operator select), ``queue.entry_arrived.v1``,
  ``queue.entry_joined.v1``, ``queue.entry_checked_in.v1`` and
  ``queue.entry_cancelled.v1`` re-evaluate the whole queue (who is next, who is called,
  whose range moved);
* the worker's queue-day stream calls ``notify_queue`` every minute for the notices that
  depend on time;
* ``queue.entry_no_show.v1`` -> at most one same-day ``queue_turn_no_show`` rebook offer
  (owner decision 2026-11-30; Queue says whether it is due).

Replays are safe: Communications dedupes per turn and purpose and enforces the per-turn
cap under a per-turn lock; the range a notice tells is logged only once its task exists.
"""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from request_engine.entrypoints.worker.outbox_runtime import OutboxEvent, OutboxInternalHandler
from request_engine.modules.catalog.contracts.patient_reasons import is_patient_reason
from request_engine.modules.communications.contracts.turn_notices import (
    TurnNoticeIntent,
    TurnNoticeRequest,
)
from request_engine.modules.queue.contracts.turn_notices import (
    CAPPED_TURN_NOTICES,
    TurnClosure,
    TurnNotice,
)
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
        # ADR 0030: a reported later start; a turn released by a closed day.
        "queue.session_delayed.v1",
        "queue.entry_released.v1",
    }
)
# ADR 0030 (F7): a closed day releases the turns it covers. The same facts also drive the
# appointments' «día cerrado» notice; the worker composition chains both handlers.
CLOSURE_EVENT_TYPES = {
    "catalog.location_closed.v1": "location_closed",
    "booking.resource_unavailable.v1": "resource_unavailable",
}


class TurnNoticeSource(Protocol):
    async def due_notices(
        self, organization_id: UUID, queue_id: UUID
    ) -> tuple[TurnNotice, ...]: ...

    async def record_told(self, notice: TurnNotice) -> None: ...


class TurnClosureSource(Protocol):
    async def release_for_closure(self, closure: TurnClosure) -> tuple[TurnNotice, ...]: ...


class TurnNoShowSource(Protocol):
    async def no_show_notice(
        self, organization_id: UUID, queue_entry_id: UUID
    ) -> TurnNotice | None: ...


# Owner decision 2026-11-30: «no vino» -> one same-day rebook offer (queue_turn_no_show).
NO_SHOW_EVENT_TYPE = "queue.entry_no_show.v1"


class QueueTurnNoticeHandler:
    def __init__(
        self,
        source: TurnNoticeSource,
        intent: TurnNoticeIntent,
        *,
        closures: TurnClosureSource | None = None,
        no_shows: TurnNoShowSource | None = None,
    ) -> None:
        self._source = source
        self._intent = intent
        self._closures = closures
        self._no_shows = no_shows

    async def handle_no_show(self, event: OutboxEvent) -> None:
        """Tell the patient once, the same day, that another day can be found (or nothing:
        a closed day, a later day, a turn no longer ``no_show``)."""

        if event.schema_version != 1 or self._no_shows is None:
            raise PermanentWorkError("unsupported_queue_no_show_event")
        raw = event.payload.get("queue_entry_id")
        if not isinstance(raw, str):
            raise PermanentWorkError("queue_turn_event_shape_invalid")
        try:
            entry_id = UUID(raw)
        except ValueError as exc:
            raise PermanentWorkError("queue_turn_event_shape_invalid") from exc
        notice = await self._no_shows.no_show_notice(event.organization_id, entry_id)
        if notice is not None:
            await self._intent.create_turn_notice(_request(notice))

    async def handle_closure(self, event: OutboxEvent) -> None:
        """Release the turns a closed day covers, then tell each released patient."""

        kind = CLOSURE_EVENT_TYPES.get(event.event_type)
        if kind is None or event.schema_version != 1 or self._closures is None:
            raise PermanentWorkError("unsupported_queue_closure_event")
        payload = event.payload
        start_at = _instant(payload.get("start_at"))
        end_at = _instant(payload.get("end_at"))
        if end_at <= start_at:
            raise PermanentWorkError("queue_closure_payload_invalid")
        reason = payload.get("patient_reason")
        if reason is not None and not is_patient_reason(reason):
            raise PermanentWorkError("queue_closure_payload_invalid")
        closure = TurnClosure(
            organization_id=event.organization_id,
            kind=kind,
            closure_id=_uuid(payload.get("exception_id")),
            location_id=(_uuid(payload.get("location_id")) if kind == "location_closed" else None),
            resource_id=(
                _uuid(payload.get("resource_id")) if kind == "resource_unavailable" else None
            ),
            start_at=start_at,
            end_at=end_at,
            patient_reason=reason,
        )
        for notice in await self._closures.release_for_closure(closure):
            await self._intent.create_turn_notice(_request(notice))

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
        handlers: dict[str, OutboxInternalHandler] = dict.fromkeys(
            QUEUE_TURN_EVENT_TYPES, self.handle
        )
        if self._closures is not None:
            handlers.update(dict.fromkeys(CLOSURE_EVENT_TYPES, self.handle_closure))
        if self._no_shows is not None:
            handlers[NO_SHOW_EVENT_TYPE] = self.handle_no_show
        return handlers


def _uuid(value: object) -> UUID:
    if not isinstance(value, str):
        raise PermanentWorkError("queue_closure_payload_invalid")
    try:
        return UUID(value)
    except ValueError as exc:
        raise PermanentWorkError("queue_closure_payload_invalid") from exc


def _instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise PermanentWorkError("queue_closure_payload_invalid")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise PermanentWorkError("queue_closure_payload_invalid") from exc
    if parsed.utcoffset() is None:
        raise PermanentWorkError("queue_closure_payload_invalid")
    return parsed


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
