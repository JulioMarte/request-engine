from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from request_engine.modules.receivables.application import errors as receivable_errors
from request_engine.modules.receivables.domain.reminders import (
    PaymentUrlNotAllowed,
    ReceivableValueInvalid,
)
from request_engine.platform.http.errors import ErrorBody, ErrorEnvelope, ErrorResolution


def _render(status_code: int, body: ErrorBody) -> JSONResponse:
    return JSONResponse(
        status_code=status_code, content=ErrorEnvelope(error=body).model_dump(mode="json")
    )


async def receivable_error_handler(_: Request, exc: Exception) -> JSONResponse:  # noqa: C901
    if isinstance(exc, receivable_errors.ReceivableNotFound):
        return _render(
            status.HTTP_404_NOT_FOUND,
            ErrorBody(
                code="receivable_not_found",
                message=str(exc),
                resolution=ErrorResolution.FIX_REQUEST,
                details={"receivable_id": str(exc.receivable_id)},
            ),
        )
    if isinstance(exc, receivable_errors.ReceivableRevisionConflict):
        return _render(
            status.HTTP_409_CONFLICT,
            ErrorBody(
                code="receivable_revision_conflict",
                message=str(exc),
                resolution=ErrorResolution.REFRESH_AND_RETRY,
                details={"current_revision": exc.current_revision},
            ),
        )
    if isinstance(exc, receivable_errors.ReceivableStateConflict):
        return _render(
            status.HTTP_409_CONFLICT,
            ErrorBody(
                code="receivable_not_pending",
                message=str(exc),
                resolution=ErrorResolution.REFRESH_AND_RETRY,
                details={"status": exc.status},
            ),
        )
    if isinstance(exc, receivable_errors.ReminderPolicyRevisionConflict):
        return _render(
            status.HTTP_409_CONFLICT,
            ErrorBody(
                code="reminder_policy_revision_conflict",
                message=str(exc),
                resolution=ErrorResolution.REFRESH_AND_RETRY,
                details={"current_revision": exc.current_revision},
            ),
        )
    if isinstance(exc, receivable_errors.ReceivablePartyNotFound):
        return _render(
            status.HTTP_404_NOT_FOUND,
            ErrorBody(
                code="party_not_found",
                message=str(exc),
                resolution=ErrorResolution.FIX_REQUEST,
                details={"party_id": str(exc.party_id)},
            ),
        )
    plan = _plan_error(exc)
    if plan is not None:
        return _render(*plan)
    if isinstance(exc, PaymentUrlNotAllowed):
        return _render(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            ErrorBody(
                code="payment_url_not_allowed",
                message=str(exc),
                resolution=ErrorResolution.FIX_REQUEST,
            ),
        )
    if isinstance(exc, ReceivableValueInvalid):
        return _render(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            ErrorBody(
                code="receivable_invalid",
                message=str(exc),
                resolution=ErrorResolution.FIX_REQUEST,
            ),
        )
    raise exc


def _plan_error(exc: Exception) -> tuple[int, ErrorBody] | None:
    if isinstance(exc, receivable_errors.PlanNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="receivable_plan_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"plan_id": str(exc.plan_id)},
        )
    if isinstance(exc, receivable_errors.PlanRevisionConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="receivable_plan_revision_conflict",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={"current_revision": exc.current_revision},
        )
    if isinstance(exc, receivable_errors.PlanStateConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="receivable_plan_state_conflict",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={"status": exc.status},
        )
    if isinstance(exc, receivable_errors.PlanScheduleImmutable):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="receivable_plan_schedule_immutable",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"plan_id": str(exc.plan_id)},
        )
    return None


def add_receivable_error_handlers(app: FastAPI) -> None:
    for error in (
        receivable_errors.ReceivableError,
        PaymentUrlNotAllowed,
        ReceivableValueInvalid,
    ):
        app.add_exception_handler(error, receivable_error_handler)
