import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from request_engine.modules.booking.contracts.lifecycle import (
    ReservationLifecycleReader,
    ReservationLifecycleSchedulingPort,
)
from request_engine.modules.booking.contracts.patient_notices import (
    NoticeFactsInvalid,
    ReservationNoticeReader,
)
from request_engine.modules.catalog.contracts.patient_reasons import is_patient_reason
from request_engine.modules.communications.contracts.patient_notices import (
    PatientNoticePort,
    PreviousSlot,
)
from request_engine.modules.communications.contracts.reservation_lifecycle import (
    ReservationLifecycleNotificationPort,
)
from request_engine.modules.delivery.contracts.access import (
    DeliveryWorkClaim,
    ReservationAccessLifecyclePort,
    ReservationAccessSource,
)
from request_engine.modules.queue.contracts.released_slot_recovery import ReleasedSlotRecoveryPort
from request_engine.platform.worker.runtime import PermanentWorkError

logger = logging.getLogger(__name__)

ReservationEventType = Literal[
    "reservation.created.v1",
    "reservation.rescheduled.v1",
    "reservation.cancelled.v1",
    # Staff moved the appointment to the right patient: re-plan its communications.
    "reservation.subject_changed.v1",
]


@dataclass(frozen=True, slots=True)
class ReservationLifecycleEvent:
    event_id: UUID
    organization_id: UUID
    reservation_id: UUID
    event_type: ReservationEventType
    released_start_at: datetime | None = None
    released_end_at: datetime | None = None
    released_location_id: UUID | None = None
    # "business" (operator override), "customer" (the patient side) or
    # "operational_recovery"; None for facts recorded before the field existed.
    initiated_by: str | None = None
    # Closed patient-facing reason code of a business change (None when not given).
    patient_reason: str | None = None


def parse_patient_reason(payload: dict[str, object], *, invalid_code: str) -> str | None:
    """The optional ``patient_reason`` of a business-change Outbox fact.

    Producers only write codes of ``catalog.contracts.patient_reasons``; anything else
    is a malformed fact (``PermanentWorkError(invalid_code)``), never free text passed
    to a patient.
    """

    raw = payload.get("patient_reason")
    if raw is None:
        return None
    if not is_patient_reason(raw):
        raise PermanentWorkError(invalid_code)
    return raw


@dataclass(frozen=True, slots=True)
class PatientNoticeComposition:
    reader: ReservationNoticeReader
    notices: PatientNoticePort


async def restore_follow_up_after_release(
    composition: PatientNoticeComposition,
    organization_id: UUID,
    released_reservation_id: UUID,
    event_id: UUID,
) -> None:
    """A cancelled or no-show Reservation may have superseded an earlier visit's recall.

    Recall bookkeeping is a side effect of the lifecycle fact: malformed booking policy
    fails closed for the recall only (logged with ids and a closed code) and never fails
    the Outbox message.
    """

    try:
        source = await composition.reader.get_follow_up_restore_source(
            organization_id, released_reservation_id
        )
    except NoticeFactsInvalid as exc:
        log_follow_up_skipped(organization_id, released_reservation_id, event_id, exc.code)
        return
    if source is not None:
        await composition.notices.restore_follow_up(
            source, released_reservation_id=released_reservation_id
        )


def log_follow_up_skipped(
    organization_id: UUID, reservation_id: UUID, event_id: UUID, code: str
) -> None:
    logger.warning(
        "follow_up_recall_skipped",
        extra={
            "organization_id": str(organization_id),
            "reservation_id": str(reservation_id),
            "outbox_event_id": str(event_id),
            "code": code,
        },
    )


async def handle_reservation_lifecycle_event(
    event: ReservationLifecycleEvent,
    *,
    worker_principal_id: UUID,
    reader: ReservationLifecycleReader,
    scheduling: ReservationLifecycleSchedulingPort,
    notifications: ReservationLifecycleNotificationPort,
    recovery: ReleasedSlotRecoveryPort,
    reservation_access: ReservationAccessLifecyclePort | None = None,
    delivery_work_claim: DeliveryWorkClaim | None = None,
    patient_notices: PatientNoticeComposition | None = None,
) -> None:
    if reservation_access is not None and delivery_work_claim is None:
        raise ValueError("Delivery lifecycle writes require the current Outbox claim")

    snapshot = await reader.get_lifecycle_snapshot(event.organization_id, event.reservation_id)
    if snapshot is None:
        return

    if event.event_type == "reservation.cancelled.v1":
        await scheduling.cancel_reservation_schedule(event.organization_id, event.reservation_id)
        await notifications.cancel_reservation_notifications(
            event.organization_id, event.reservation_id
        )
        if reservation_access is not None:
            assert delivery_work_claim is not None
            await reservation_access.revoke_reservation_access(
                event.organization_id,
                event.reservation_id,
                work_claim=delivery_work_claim,
            )
        if patient_notices is not None and event.initiated_by == "business":
            notice = await patient_notices.reader.get_notice(
                event.organization_id, event.reservation_id
            )
            if notice is not None:
                await patient_notices.notices.notify_business_cancellation(
                    notice, patient_reason=event.patient_reason
                )
        if patient_notices is not None:
            await restore_follow_up_after_release(
                patient_notices, event.organization_id, event.reservation_id, event.event_id
            )
    else:
        await scheduling.reconcile_reservation_schedule(snapshot, source_event_id=event.event_id)
        await notifications.reconcile_reservation_notifications(
            snapshot, source_event_id=event.event_id
        )
        if reservation_access is not None:
            assert delivery_work_claim is not None
            await reservation_access.reconcile_reservation_access(
                ReservationAccessSource(
                    organization_id=snapshot.organization_id,
                    reservation_id=snapshot.reservation_id,
                    offering_version_id=snapshot.offering_version_id,
                    subject_party_id=snapshot.subject_party_id,
                    location_id=snapshot.location_id,
                    start_at=snapshot.start_at,
                    end_at=snapshot.end_at,
                    status=snapshot.status,
                    revision=snapshot.revision,
                ),
                work_claim=delivery_work_claim,
            )
        if patient_notices is not None:
            await _business_change_notices(event, patient_notices)

    if event.event_type in {"reservation.cancelled.v1", "reservation.rescheduled.v1"}:
        slot = await reader.get_released_slot(
            event.organization_id,
            event.reservation_id,
            event_type=event.event_type,
            released_start_at=event.released_start_at,
            released_end_at=event.released_end_at,
            released_location_id=event.released_location_id,
        )
        if slot is not None:
            await recovery.recover_released_slot(
                slot,
                source_event_id=event.event_id,
                principal_id=worker_principal_id,
            )


async def _business_change_notices(
    event: ReservationLifecycleEvent, composition: PatientNoticeComposition
) -> None:
    notice = await composition.reader.get_notice(event.organization_id, event.reservation_id)
    if notice is None:
        return
    # A confirmed Reservation of the same service supersedes pending follow-up recalls,
    # whoever booked or moved it.
    await composition.notices.withdraw_superseded_follow_ups(notice)
    if (
        event.event_type == "reservation.rescheduled.v1"
        and event.initiated_by == "business"
        and event.released_start_at is not None
        and event.released_end_at is not None
    ):
        await composition.notices.notify_business_reschedule(
            notice,
            previous=PreviousSlot(
                start_at=event.released_start_at,
                end_at=event.released_end_at,
                location_id=event.released_location_id,
            ),
            patient_reason=event.patient_reason,
        )
