from typing import Any

from fastapi import Request, status
from fastapi.responses import JSONResponse

from request_engine.modules.booking.application import errors as booking_errors
from request_engine.platform.http.errors import ErrorBody, ErrorEnvelope, ErrorResolution


async def booking_error_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, booking_errors.BookingError):
        raise exc
    status_code, body = _booking_error(exc)
    content = ErrorEnvelope(error=body).model_dump(mode="json")
    return JSONResponse(status_code=status_code, content=content)


def _status_conflict_fields(exc: booking_errors.ReservationStateConflict) -> dict[str, Any]:
    return {
        "message": str(exc),
        "resolution": ErrorResolution.REFRESH_AND_RETRY,
        "details": {"reservation_id": str(exc.reservation_id), "status": exc.status},
    }


def _booking_error(exc: booking_errors.BookingError) -> tuple[int, ErrorBody]:
    if isinstance(exc, booking_errors.AppointmentOptionInvalid):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="appointment_option_invalid",
            message="the appointment option is invalid for this request",
            resolution=ErrorResolution.FIX_REQUEST,
            details={},
        )
    if isinstance(exc, booking_errors.AppointmentOptionExpired):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="appointment_option_expired",
            message="the appointment option has expired",
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details={},
        )
    if isinstance(exc, booking_errors.AppointmentOptionStale):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="appointment_option_stale",
            message="the appointment option no longer matches current booking configuration",
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={},
        )
    if isinstance(exc, booking_errors.OfferingVersionNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="offering_version_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"offering_version_id": str(exc.offering_version_id)},
        )
    if isinstance(exc, booking_errors.ReservationNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="reservation_not_found",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={"reservation_id": str(exc.reservation_id)},
        )
    if isinstance(exc, booking_errors.SubjectAuthorityRequired):
        return status.HTTP_403_FORBIDDEN, ErrorBody(
            code="party_authority_required",
            message="the actor is not authorized to act for this Party",
            resolution=ErrorResolution.REQUEST_AUTHORITY,
            details={
                "party_id": str(exc.subject_party_id),
                "authority_anchor": "subject",
                "scope_key": exc.scope_key,
            },
        )
    if isinstance(exc, booking_errors.ReservationRevisionConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="revision_conflict",
            message="the aggregate changed since it was read",
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={
                "aggregate_kind": "Reservation",
                "aggregate_id": str(exc.reservation_id),
                "expected_revision": exc.expected,
                "current_revision": exc.actual,
            },
        )
    if isinstance(exc, booking_errors.OfferingVersionNotBookable):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="offering_not_bookable",
            message=str(exc),
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details={"offering_version_id": str(exc.offering_version_id)},
        )
    if isinstance(exc, booking_errors.OfferingIsArrivalOnly):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="offering_is_arrival_only",
            message=(
                "this service is attended by arrival order: no times are offered; "
                "take a turn in one of its queues (queue_join)"
            ),
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details={
                "offering_id": str(exc.offering_id),
                "offering_version_id": str(exc.offering_version_id),
                "queues": [
                    {"queue_id": str(queue_id), "display_name": name}
                    for queue_id, name in exc.queues
                ],
            },
        )
    if isinstance(exc, booking_errors.AppointmentUnavailable):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="appointment_unavailable",
            message="the requested appointment is unavailable",
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details={},
        )
    if isinstance(exc, booking_errors.ReservationNotConfirmed):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="reservation_not_confirmed", **_status_conflict_fields(exc)
        )
    if isinstance(exc, booking_errors.ReservationNotCancellable):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="reservation_not_cancellable", **_status_conflict_fields(exc)
        )
    if isinstance(exc, booking_errors.ReservationNotReschedulable):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="reservation_not_reschedulable", **_status_conflict_fields(exc)
        )
    if isinstance(exc, booking_errors.ReservationAlreadyServed):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="reservation_already_served",
            message="the visit for this reservation was already completed; "
            "it can no longer be cancelled or rescheduled",
            resolution=ErrorResolution.NONE,
            details={"reservation_id": str(exc.reservation_id)},
        )
    if isinstance(exc, booking_errors.SubjectPartyNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="party_not_found",
            message="the Party does not exist in this organization or is inactive",
            resolution=ErrorResolution.FIX_REQUEST,
            details={"party_id": str(exc.party_id)},
        )
    if isinstance(exc, booking_errors.ReservationNotChangeable):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="reservation_not_changeable",
            message=str(exc),
            resolution=ErrorResolution.NONE,
            details={"reservation_id": str(exc.reservation_id), "reason": exc.reason},
        )
    if isinstance(exc, booking_errors.HumanStaffRequired):
        return status.HTTP_403_FORBIDDEN, ErrorBody(
            code="human_staff_required",
            message="this operation is reserved to human staff",
            resolution=ErrorResolution.REQUEST_AUTHORITY,
            details={},
        )
    if isinstance(exc, booking_errors.ClosureNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="closure_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"closure_id": str(exc.closure_id)},
        )
    if isinstance(exc, booking_errors.ClosureOfferRunNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="closure_offer_run_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"run_id": str(exc.run_id)},
        )
    if isinstance(exc, booking_errors.ClosureOfferNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="closure_offer_not_found",
            message="there is no open closure offer for this appointment",
            resolution=ErrorResolution.NONE,
            details={},
        )
    if isinstance(exc, booking_errors.ClosureOfferSlotUnavailable):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="closure_offer_slot_unavailable",
            message="that held time is no longer available; search another one",
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details={"slot": exc.ordinal},
        )
    if isinstance(exc, booking_errors.ClosureOfferRevisionConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="revision_conflict",
            message="the aggregate changed since it was read",
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={
                "aggregate_kind": "ClosureOfferItem",
                "aggregate_id": str(exc.item_id),
                "expected_revision": exc.expected,
                "current_revision": exc.actual,
            },
        )
    if isinstance(exc, booking_errors.ArrivalEstimateInvalid):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="arrival_estimate_invalid",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"reservation_id": str(exc.reservation_id), "reason": exc.reason},
        )
    if isinstance(exc, booking_errors.AppointmentNoteInvalid):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="appointment_note_invalid",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"reason": exc.reason},
        )
    if isinstance(exc, booking_errors.AppointmentNoteSupersedesUnknown):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="appointment_note_supersedes_invalid",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={
                "reservation_id": str(exc.reservation_id),
                "supersedes_note_id": str(exc.supersedes_note_id),
            },
        )
    if isinstance(exc, booking_errors.AppointmentNoteAuthorUnavailable):
        return status.HTTP_403_FORBIDDEN, ErrorBody(
            code="appointment_note_author_unavailable",
            message=str(exc),
            resolution=ErrorResolution.REQUEST_AUTHORITY,
            details={},
        )
    if isinstance(exc, booking_errors.VisitKindNotAllowed):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="visit_kind_not_allowed",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"visit_kind": exc.visit_kind},
        )
    if isinstance(exc, booking_errors.PatientReasonNotApplicable):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="patient_reason_not_applicable",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"reservation_id": str(exc.reservation_id)},
        )
    if isinstance(exc, booking_errors.InvalidResourceSelection):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="invalid_resource_selection",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"reason": exc.reason},
        )
    if isinstance(exc, booking_errors.BookingConfigurationError):
        return status.HTTP_500_INTERNAL_SERVER_ERROR, ErrorBody(
            code="booking_configuration_error",
            message="the configured booking capability is invalid",
            resolution=ErrorResolution.OPERATOR_INTERVENTION,
            details={"reason": exc.reason},
        )
    return status.HTTP_500_INTERNAL_SERVER_ERROR, ErrorBody(
        code="booking_error",
        message="the booking command failed",
        resolution=ErrorResolution.OPERATOR_INTERVENTION,
    )
