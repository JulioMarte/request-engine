from fastapi import Request, status
from fastapi.responses import JSONResponse

from request_engine.modules.queue.api.live_error_mapping import live_queue_error
from request_engine.modules.queue.api.turn_day_error_mapping import turn_day_error
from request_engine.modules.queue.api.waitlist_error_mapping import waitlist_error
from request_engine.modules.queue.application.errors import (
    ActiveQueueEntryNotFound,
    AlreadyInQueue,
    QueueConfigurationConflict,
    QueueDisplayCodeTaken,
    QueueEntryNotArrivable,
    QueueEntryNotCancellable,
    QueueEntryNotFound,
    QueueEntryRevisionConflict,
    QueueError,
    QueueInactive,
    QueueNotFound,
    QueuePolicyRevisionConflict,
    QueueTurnNotAdmissible,
    ReservationAlreadyServed,
    ReservationNotToday,
    ServiceQueueHasActiveEntries,
    ServiceQueueRevisionConflict,
    ServiceQueueStateUnchanged,
    SubjectAuthorityRequired,
    TenantReferenceNotUsable,
)
from request_engine.platform.http.errors import ErrorBody, ErrorEnvelope, ErrorResolution


async def queue_error_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, QueueError):
        raise exc
    status_code, body = _queue_error(exc)
    return JSONResponse(
        status_code=status_code,
        content=ErrorEnvelope(error=body).model_dump(mode="json"),
    )


def _queue_error(exc: QueueError) -> tuple[int, ErrorBody]:
    mapped_waitlist = waitlist_error(exc)
    if mapped_waitlist is not None:
        return mapped_waitlist
    mapped_live = live_queue_error(exc)
    if mapped_live is not None:
        return mapped_live
    mapped_day = turn_day_error(exc)
    if mapped_day is not None:
        return mapped_day
    if isinstance(exc, QueueConfigurationConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="queue_configuration_conflict",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
        )
    if isinstance(exc, TenantReferenceNotUsable):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="tenant_reference_not_usable",
            message="a referenced entity is not usable for this tenant",
            resolution=ErrorResolution.FIX_REQUEST,
            details={"reference_kind": exc.reference_kind},
        )
    if isinstance(exc, SubjectAuthorityRequired):
        return status.HTTP_403_FORBIDDEN, ErrorBody(
            code="party_authority_required",
            message=str(exc),
            resolution=ErrorResolution.REQUEST_AUTHORITY,
            details={
                "party_id": str(exc.subject_party_id),
                "authority_anchor": "subject",
                "scope_key": exc.scope_key,
            },
        )
    if isinstance(exc, QueueNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="queue_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"queue_id": str(exc.queue_id)},
        )
    if isinstance(exc, QueueEntryNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="queue_entry_not_found",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={
                "queue_id": str(exc.queue_id),
                "queue_entry_id": str(exc.entry_id),
            },
        )
    if isinstance(exc, QueueEntryRevisionConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="revision_conflict",
            message="the aggregate changed since it was read",
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={
                "aggregate_kind": "QueueEntry",
                "aggregate_id": str(exc.entry_id),
                "expected_revision": exc.expected,
                "current_revision": exc.actual,
            },
        )
    mapped_turn = _turn_error(exc)
    if mapped_turn is not None:
        return mapped_turn
    mapped_configuration = _service_queue_configuration_error(exc)
    if mapped_configuration is not None:
        return mapped_configuration
    if isinstance(exc, QueueInactive):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="queue_inactive",
            message=str(exc),
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details={"queue_id": str(exc.queue_id)},
        )
    if isinstance(exc, AlreadyInQueue):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="already_in_queue",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={
                "queue_id": str(exc.queue_id),
                "subject_party_id": str(exc.subject_party_id),
            },
        )
    if isinstance(exc, ReservationAlreadyServed):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="reservation_already_served",
            message="the visit for this reservation was already completed; "
            "it cannot be checked in or added to a queue again",
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details={"reservation_id": str(exc.reservation_id)},
        )
    if isinstance(exc, ReservationNotToday):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="reservation_not_today",
            message="the appointment is on another day; it can be checked in or added to a "
            "queue only on its own day (in the queue's timezone)",
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details={
                "reservation_id": str(exc.reservation_id),
                "reservation_local_date": exc.reservation_date.isoformat(),
                "service_date": exc.service_date.isoformat(),
            },
        )
    if isinstance(exc, ActiveQueueEntryNotFound):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="active_queue_entry_not_found",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={
                "queue_id": str(exc.queue_id),
                "subject_party_id": str(exc.subject_party_id),
            },
        )
    if isinstance(exc, QueueEntryNotCancellable):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="queue_entry_not_cancellable",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={"entry_id": str(exc.entry_id), "status": exc.status},
        )
    return status.HTTP_500_INTERNAL_SERVER_ERROR, ErrorBody(
        code="queue_error",
        message="the queue command failed",
        resolution=ErrorResolution.OPERATOR_INTERVENTION,
    )


def _service_queue_configuration_error(exc: QueueError) -> tuple[int, ErrorBody] | None:
    if isinstance(exc, ServiceQueueRevisionConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="service_queue_revision_conflict",
            message="the ServiceQueue changed since it was read",
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={
                "queue_id": str(exc.queue_id),
                "expected_revision": exc.expected,
                "current_revision": exc.actual,
            },
        )
    if isinstance(exc, ServiceQueueStateUnchanged):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="service_queue_state_unchanged",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={"queue_id": str(exc.queue_id), "active": exc.active},
        )
    if isinstance(exc, QueueDisplayCodeTaken):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="queue_display_code_taken",
            message="another active queue of this business already shows this letter",
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details={"queue_id": str(exc.queue_id), "display_code": exc.display_code},
        )
    if isinstance(exc, ServiceQueueHasActiveEntries):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="service_queue_has_active_entries",
            message="finish, mark no-show or cancel the waiting, called and serving "
            "entries before closing the queue",
            resolution=ErrorResolution.OPERATOR_INTERVENTION,
            details={
                "queue_id": str(exc.queue_id),
                "waiting": exc.waiting,
                "called": exc.called,
                "serving": exc.serving,
            },
        )
    return None


def _turn_error(exc: QueueError) -> tuple[int, ErrorBody] | None:
    if isinstance(exc, QueueTurnNotAdmissible):
        details: dict[str, object] = {
            **exc.details,
            "queue_id": str(exc.queue_id),
            "reason": exc.reason,
        }
        if exc.opens_at is not None:
            details["opens_at_local"] = exc.opens_at
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="queue_turn_not_admissible",
            message=str(exc),
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details=details,
        )
    if isinstance(exc, QueueEntryNotArrivable):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="queue_entry_not_arrivable",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={"entry_id": str(exc.entry_id), "status": exc.status},
        )
    if isinstance(exc, QueuePolicyRevisionConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="revision_conflict",
            message="the queue policy changed since it was read",
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={
                "aggregate_kind": "ServiceQueuePolicy",
                "aggregate_id": str(exc.queue_id),
                "expected_revision": exc.expected,
                "current_revision": exc.actual,
            },
        )
    return None
