"""Outbox composition for patient notices that are not Reservation lifecycle changes.

* ``reservation.checked_in.v1`` / ``service_session.completed.v1`` -> schedule the
  per-service follow-up recall (``follow_up_due``) when the service has
  ``follow_up_after_days``;
* ``catalog.location_closed.v1`` / ``booking.resource_unavailable.v1`` -> one
  ``reservation_changed`` (``reason = day_closed``) notice per confirmed future
  Reservation the closed range now covers. The Reservations are NOT cancelled: the
  patient is told and the assistant offers new times.

Each handler reads current Booking facts after the source transaction committed and
creates notices under deterministic dedupe keys, so an Outbox retry is a no-op.
"""

from datetime import datetime
from uuid import UUID

from request_engine.entrypoints.worker.outbox_runtime import OutboxEvent, OutboxInternalHandler
from request_engine.entrypoints.worker.reservation_lifecycle import PatientNoticeComposition
from request_engine.modules.communications.contracts.patient_notices import (
    ClosureKind,
    ClosureNotice,
)
from request_engine.platform.worker.runtime import PermanentWorkError

FOLLOW_UP_EVENT_TYPES = frozenset({"reservation.checked_in.v1", "service_session.completed.v1"})
CLOSURE_EVENT_TYPES: dict[str, ClosureKind] = {
    "catalog.location_closed.v1": "location_closed",
    "booking.resource_unavailable.v1": "resource_unavailable",
}


class PatientNoticeOutboxHandler:
    def __init__(self, composition: PatientNoticeComposition) -> None:
        self._reader = composition.reader
        self._notices = composition.notices

    async def handle_attendance(self, event: OutboxEvent) -> None:
        if event.event_type == "reservation.checked_in.v1":
            if event.aggregate_kind != "Reservation" or event.aggregate_id is None:
                raise PermanentWorkError("patient_notice_event_shape_invalid")
            reservation_id: UUID | None = event.aggregate_id
        else:
            queue_entry_id = _uuid(event.payload.get("queue_entry_id"))
            reservation_id = await self._reader.reservation_for_queue_entry(
                event.organization_id, queue_entry_id
            )
        if reservation_id is None:
            return  # a walk-in visit has no Reservation and no booked service rule
        source = await self._reader.get_follow_up_source(event.organization_id, reservation_id)
        if source is not None:
            await self._notices.schedule_follow_up(source)

    async def handle_closure(self, event: OutboxEvent) -> None:
        kind = CLOSURE_EVENT_TYPES.get(event.event_type)
        if kind is None or event.schema_version != 1:
            raise PermanentWorkError("unsupported_patient_notice_event")
        closure = ClosureNotice(
            kind=kind,
            closure_id=_uuid(event.payload.get("exception_id")),
            start_at=_instant(event.payload.get("start_at")),
            end_at=_instant(event.payload.get("end_at")),
        )
        if closure.end_at <= closure.start_at:
            raise PermanentWorkError("patient_notice_payload_invalid")
        location_id = _uuid(event.payload.get("location_id")) if kind == "location_closed" else None
        resource_id = (
            _uuid(event.payload.get("resource_id")) if kind == "resource_unavailable" else None
        )
        affected = await self._reader.list_closure_affected(
            event.organization_id,
            location_id=location_id,
            resource_id=resource_id,
            start_at=closure.start_at,
            end_at=closure.end_at,
        )
        for notice in affected:
            await self._notices.notify_closure(notice, closure=closure)

    def handlers(self) -> dict[str, OutboxInternalHandler]:
        handlers: dict[str, OutboxInternalHandler] = dict.fromkeys(
            FOLLOW_UP_EVENT_TYPES, self.handle_attendance
        )
        handlers.update(dict.fromkeys(CLOSURE_EVENT_TYPES, self.handle_closure))
        return handlers


def _uuid(value: object) -> UUID:
    if not isinstance(value, str):
        raise PermanentWorkError("patient_notice_payload_invalid")
    try:
        return UUID(value)
    except ValueError as exc:
        raise PermanentWorkError("patient_notice_payload_invalid") from exc


def _instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise PermanentWorkError("patient_notice_payload_invalid")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise PermanentWorkError("patient_notice_payload_invalid") from exc
    if parsed.utcoffset() is None:
        raise PermanentWorkError("patient_notice_payload_invalid")
    return parsed
