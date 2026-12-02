"""Transport-global HTTP error mapping for the process entrypoint.

The frozen V3 public API proof scans this module for its literal error codes;
keep those handlers and literals here.
"""

from collections.abc import Mapping

from fastapi import HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from request_engine.platform.http.errors import ErrorBody, ErrorEnvelope, ErrorResolution
from request_engine.platform.idempotency.errors import IdempotencyConflict
from request_engine.platform.security.action_proof import ActionProofInvalid, ActionProofMismatch
from request_engine.platform.security.freshness import (
    PhishingResistantAuthenticationRequired,
    ReauthenticationRequired,
    RecentAuthenticationRequired,
    RecoveryCompletionRequired,
)
from request_engine.platform.security.http import (
    AuthenticationRequired,
    CapabilityRequired,
    request_correlation_id,
)
from request_engine.platform.security.webauthn import WebAuthnOriginNotAllowed


def render_error_response(
    status_code: int,
    body: ErrorBody,
    *,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=ErrorEnvelope(error=body).model_dump(mode="json"),
        headers=headers,
    )


async def unexpected_error_handler(request: Request, _: Exception) -> JSONResponse:
    """Do not expose exception text or infer rollback from a failed response.

    Starlette invokes this last-resort handler outside user middleware. Explicit
    correlation and cache headers therefore cannot depend on middleware returning.
    A failure after response headers were sent cannot replace that response.
    """
    return render_error_response(
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        ErrorBody(
            code="internal_error",
            message="An unexpected error occurred; the operation outcome may be uncertain",
            retryable=False,
            resolution=ErrorResolution.OPERATOR_INTERVENTION,
        ),
        headers={
            "X-Correlation-ID": str(request_correlation_id(request)),
            "Cache-Control": "no-store",
        },
    )


async def password_work_capacity_exceeded_handler(request: Request, _: Exception) -> JSONResponse:
    """Busy password admission has not executed the refused credential work."""
    return render_error_response(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        ErrorBody(
            code="password_work_capacity_exceeded",
            message="Password processing is temporarily at capacity",
            retryable=True,
            resolution=ErrorResolution.RETRY_SAME_REQUEST,
        ),
        headers={
            "Retry-After": "1",
            "X-Correlation-ID": str(request_correlation_id(request)),
            "Cache-Control": "no-store",
        },
    )


async def authentication_required_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, AuthenticationRequired):
        raise exc
    return render_error_response(
        status.HTTP_401_UNAUTHORIZED,
        ErrorBody(
            code="authentication_required",
            message="authentication is required",
            resolution=ErrorResolution.REAUTHENTICATE,
        ),
        headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
    )


async def capability_required_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, CapabilityRequired):
        raise exc
    return render_error_response(
        status.HTTP_403_FORBIDDEN,
        ErrorBody(
            code="capability_required",
            message="the authenticated actor lacks a required capability",
            resolution=ErrorResolution.REQUEST_AUTHORITY,
            details={"capability": exc.capability},
        ),
    )


async def reauthentication_required_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, ReauthenticationRequired):
        raise exc
    return render_error_response(
        status.HTTP_403_FORBIDDEN,
        ErrorBody(
            code="reauthentication_required",
            message="a recent reauthentication of the current identity is required",
            resolution=ErrorResolution.REAUTHENTICATE,
        ),
        headers={"Cache-Control": "no-store"},
    )


async def action_proof_invalid_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, ActionProofInvalid):
        raise exc
    return render_error_response(
        status.HTTP_403_FORBIDDEN,
        ErrorBody(
            code="action_proof_invalid",
            message="the passkey approval is unknown, already used, expired or not yours",
            resolution=ErrorResolution.REAUTHENTICATE,
        ),
        headers={"Cache-Control": "no-store"},
    )


async def webauthn_origin_not_allowed_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, WebAuthnOriginNotAllowed):
        raise exc
    return render_error_response(
        status.HTTP_403_FORBIDDEN,
        ErrorBody(
            code="webauthn_origin_not_allowed",
            message="passkeys are not served for this browser origin",
            resolution=ErrorResolution.FIX_REQUEST,
        ),
        headers={"Cache-Control": "no-store"},
    )


async def action_proof_mismatch_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, ActionProofMismatch):
        raise exc
    return render_error_response(
        status.HTTP_403_FORBIDDEN,
        ErrorBody(
            code="action_proof_mismatch",
            message="the passkey approval was given for a different action",
            resolution=ErrorResolution.FIX_REQUEST,
        ),
        headers={"Cache-Control": "no-store"},
    )


async def phishing_resistant_auth_required_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, PhishingResistantAuthenticationRequired):
        raise exc
    return render_error_response(
        status.HTTP_403_FORBIDDEN,
        ErrorBody(
            code="phishing_resistant_auth_required",
            message="a recent phishing-resistant authentication is required",
            resolution=ErrorResolution.REAUTHENTICATE,
        ),
        headers={"Cache-Control": "no-store"},
    )


async def recovery_completion_required_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RecoveryCompletionRequired):
        raise exc
    return render_error_response(
        status.HTTP_403_FORBIDDEN,
        ErrorBody(
            code="recovery_completion_required",
            message="complete account recovery with a recent phishing-resistant proof",
            resolution=ErrorResolution.REAUTHENTICATE,
        ),
        headers={"Cache-Control": "no-store"},
    )


async def recent_authentication_required_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RecentAuthenticationRequired):
        raise exc
    return render_error_response(
        status.HTTP_403_FORBIDDEN,
        ErrorBody(
            code="recent_authentication_required",
            message="a recent strong authentication is required",
            resolution=ErrorResolution.REAUTHENTICATE,
        ),
        headers={"Cache-Control": "no-store"},
    )


async def idempotency_conflict_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, IdempotencyConflict):
        raise exc
    return render_error_response(
        status.HTTP_409_CONFLICT,
        ErrorBody(
            code="idempotency_conflict",
            message="the idempotency key was already used for a different command",
            resolution=ErrorResolution.FIX_REQUEST,
            details={"capability": exc.capability, "idempotency_key": exc.idempotency_key},
        ),
    )


async def request_validation_error_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):
        raise exc
    fields = [
        {
            "location": list(error.get("loc", ())),
            "message": str(error.get("msg", "invalid value")),
            "type": str(error.get("type", "validation_error")),
        }
        for error in exc.errors()
    ]
    return render_error_response(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        ErrorBody(
            code="validation_failed",
            message="the request did not satisfy the operation input contract",
            resolution=ErrorResolution.FIX_REQUEST,
            details={"fields": fields},
        ),
    )


async def http_exception_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, HTTPException):
        raise exc
    if exc.status_code == status.HTTP_404_NOT_FOUND:
        code = "not_found"
    elif exc.status_code == status.HTTP_405_METHOD_NOT_ALLOWED:
        code = "method_not_allowed"
    else:
        code = "http_error"
    return render_error_response(
        exc.status_code,
        ErrorBody(
            code=code,
            message=exc.detail,
            resolution=ErrorResolution.FIX_REQUEST,
            details={"status_code": exc.status_code},
        ),
        headers=exc.headers,
    )


async def integrity_error_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, IntegrityError):
        raise exc
    sqlstate = getattr(exc.orig, "sqlstate", None)
    if sqlstate == "23505":
        return render_error_response(
            status.HTTP_409_CONFLICT,
            ErrorBody(
                code="conflict",
                message="the command conflicts with existing authoritative state",
                resolution=ErrorResolution.REFRESH_AND_RETRY,
            ),
        )
    return render_error_response(
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        ErrorBody(
            code="database_integrity_error",
            message="the command violated an authoritative database invariant",
            resolution=ErrorResolution.OPERATOR_INTERVENTION,
        ),
    )
