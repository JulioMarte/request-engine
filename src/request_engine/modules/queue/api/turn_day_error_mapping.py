"""HTTP mapping of the session / later-day errors (ADR 0030)."""

from fastapi import status

from request_engine.modules.queue.application.errors import QueueError
from request_engine.modules.queue.application.turn_day_errors import (
    QueueDayRangeInvalid,
    QueueDelayInvalid,
    QueueSessionHasFutureTurns,
    QueueSessionInvalid,
    QueueSessionNameTaken,
    QueueSessionNotFound,
    QueueSessionOverlap,
    QueueSessionRequired,
    QueueSessionRevisionConflict,
)
from request_engine.platform.http.errors import ErrorBody, ErrorResolution


def turn_day_error(exc: QueueError) -> tuple[int, ErrorBody] | None:  # noqa: C901
    if isinstance(exc, QueueSessionNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="queue_session_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"queue_id": str(exc.queue_id), "queue_session_id": str(exc.session_id)},
        )
    if isinstance(exc, QueueSessionInvalid):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="queue_session_invalid",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"reason": exc.reason},
        )
    if isinstance(exc, QueueSessionOverlap):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="queue_session_overlap",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={
                "other_queue_session_id": str(exc.other_session_id),
                "other_display_name": exc.other_name,
            },
        )
    if isinstance(exc, QueueSessionNameTaken):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="queue_session_name_taken",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"display_name": exc.display_name},
        )
    if isinstance(exc, QueueSessionRevisionConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="revision_conflict",
            message="the session changed since it was read",
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={
                "aggregate_kind": "QueueSession",
                "aggregate_id": str(exc.session_id),
                "expected_revision": exc.expected,
                "current_revision": exc.actual,
            },
        )
    if isinstance(exc, QueueSessionHasFutureTurns):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="queue_session_has_active_turns",
            message=str(exc),
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details={
                "queue_session_id": str(exc.session_id),
                "active_turns": exc.active_turns,
                "first_service_date": exc.first_date.isoformat(),
            },
        )
    if isinstance(exc, QueueSessionRequired):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="queue_session_required",
            message=str(exc),
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details={
                "queue_id": str(exc.queue_id),
                "service_date": exc.service_date.isoformat(),
                "sessions": list(exc.sessions),
            },
        )
    if isinstance(exc, QueueDelayInvalid):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="queue_delay_invalid",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"reason": exc.reason},
        )
    if isinstance(exc, QueueDayRangeInvalid):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="queue_day_range_invalid",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"reason": exc.reason},
        )
    return None
