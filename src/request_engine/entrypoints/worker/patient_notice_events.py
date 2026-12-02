"""Outbox composition for patient notices that are not Reservation lifecycle changes.

* ``reservation.checked_in.v1`` / ``service_session.completed.v1`` -> schedule the
  per-service follow-up recall (``follow_up_due``) when the service has
  ``follow_up_after_days``;
* ``reservation.no_show_recorded.v1`` -> restore the recall of the subject's previous
  attended visit that this Reservation had superseded (``reservation.cancelled.v1``
  does the same from the lifecycle handler) and, the same day and outside a closed day,
  tell the patient once (``appointment_no_show``, owner decision 2026-11-30);
* ``catalog.location_closed.v1`` / ``booking.resource_unavailable.v1`` -> one
  ``reservation_changed`` (``reason = day_closed``) notice per subject for the confirmed
  future Reservations the closed range now covers (earliest one is the anchor). The
  Reservations are NOT cancelled: the patient is told and the assistant offers new
  times. Their reminders of the closed time that were written and not yet sent are
  withdrawn (the later ones are refused when they fire, ``inside_closure``).

Each handler reads current Booking facts after the source transaction committed and
creates notices under deterministic dedupe keys, so an Outbox retry is a no-op.
"""

from datetime import datetime
from uuid import UUID

from request_engine.entrypoints.worker.outbox_runtime import OutboxEvent, OutboxInternalHandler
from request_engine.entrypoints.worker.reservation_lifecycle import (
    PatientNoticeComposition,
    log_follow_up_skipped,
    parse_patient_reason,
    restore_follow_up_after_release,
)
from request_engine.modules.booking.contracts.closure_offers import ClosureOfferWork
from request_engine.modules.booking.contracts.patient_notices import NoticeFactsInvalid
from request_engine.modules.communications.contracts.patient_notices import (
    ClosureKind,
    ClosureNotice,
)
from request_engine.platform.worker.runtime import PermanentWorkError

FOLLOW_UP_EVENT_TYPES = frozenset({"reservation.checked_in.v1", "service_session.completed.v1"})
NO_SHOW_EVENT_TYPE = "reservation.no_show_recorded.v1"
CLOSURE_EVENT_TYPES: dict[str, ClosureKind] = {
    "catalog.location_closed.v1": "location_closed",
    "booking.resource_unavailable.v1": "resource_unavailable",
}


class PatientNoticeOutboxHandler:
    def __init__(
        self,
        composition: PatientNoticeComposition,
        *,
        closure_offers: ClosureOfferWork | None = None,
    ) -> None:
        self._composition = composition
        # Appointments a closure offer run covers get the offer, not this generic notice.
        self._closure_offers = closure_offers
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
        try:
            source = await self._reader.get_follow_up_source(event.organization_id, reservation_id)
        except NoticeFactsInvalid as exc:
            # The recall is a side effect: a malformed booking policy skips it (logged)
            # and the attendance fact itself still completes and is published.
            log_follow_up_skipped(event.organization_id, reservation_id, event.id, exc.code)
            return
        if source is not None:
            await self._notices.schedule_follow_up(source)

    async def handle_no_show(self, event: OutboxEvent) -> None:
        if event.aggregate_kind != "Reservation" or event.aggregate_id is None:
            raise PermanentWorkError("patient_notice_event_shape_invalid")
        await restore_follow_up_after_release(
            self._composition, event.organization_id, event.aggregate_id, event.id
        )
        # Owner decision 2026-11-30: one same-day offer of another date (Booking says
        # whether it is due: still a no-show, today, not inside a closed day).
        notice = await self._reader.get_no_show_notice(event.organization_id, event.aggregate_id)
        if notice is not None:
            await self._notices.notify_no_show(notice)

    async def handle_closure(self, event: OutboxEvent) -> None:
        kind = CLOSURE_EVENT_TYPES.get(event.event_type)
        if kind is None or event.schema_version != 1:
            raise PermanentWorkError("unsupported_patient_notice_event")
        closure = ClosureNotice(
            kind=kind,
            closure_id=_uuid(event.payload.get("exception_id")),
            start_at=_instant(event.payload.get("start_at")),
            end_at=_instant(event.payload.get("end_at")),
            patient_reason=parse_patient_reason(
                event.payload, invalid_code="patient_notice_payload_invalid"
            ),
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
        # Every covered appointment, offered another day or not: a reminder of the closed
        # time that is still waiting to be sent is withdrawn.
        await self._notices.withdraw_closed_time_reminders(affected)
        if self._closure_offers is not None:
            enrolled = await self._closure_offers.enrolled_reservations(
                event.organization_id, closure.closure_id
            )
            affected = tuple(
                notice for notice in affected if notice.snapshot.reservation_id not in enrolled
            )
        await self._notices.notify_closure(affected, closure=closure)

    def handlers(self) -> dict[str, OutboxInternalHandler]:
        handlers: dict[str, OutboxInternalHandler] = dict.fromkeys(
            FOLLOW_UP_EVENT_TYPES, self.handle_attendance
        )
        handlers.update(dict.fromkeys(CLOSURE_EVENT_TYPES, self.handle_closure))
        handlers[NO_SHOW_EVENT_TYPE] = self.handle_no_show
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
