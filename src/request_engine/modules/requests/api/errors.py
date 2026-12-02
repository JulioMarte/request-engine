from fastapi import Request, status
from fastapi.responses import JSONResponse

from request_engine.modules.requests.application.errors import (
    ConsentHolderProofRequired,
    ConsentHolderUnreachable,
    ConsentNotRequired,
    ConsentRequestAlreadyLive,
    ConsentRequestInvalid,
    ConsentRequestNotExpired,
    ConsentRequestNotFound,
    ConsentRequestNotPending,
    ConsentRevisionConflict,
    ConsentStaffOnly,
    ConsentTargetNotChangeable,
    ExternalCorrelationConflict,
    RequestDefinitionConfigurationConflict,
    RequestDefinitionInactive,
    RequestDefinitionNotFound,
    RequestDefinitionVersionNotFound,
    RequestError,
    RequestNotFound,
    RequestNotOpen,
    RequestPartyAuthorityRequired,
    RequestPartyNotUsable,
    RequestPayloadInvalid,
    RequestResultAlreadyRecorded,
    RequestResultNotDefined,
    RequestResultRequired,
    RequestRevisionConflict,
    ThirdPartyConsentError,
    UnsupportedRequestSchema,
)
from request_engine.platform.http.errors import ErrorBody, ErrorEnvelope, ErrorResolution


async def request_error_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestError):
        raise exc
    status_code, body = _request_error(exc)
    return JSONResponse(
        status_code=status_code,
        content=ErrorEnvelope(error=body).model_dump(mode="json"),
    )


def _request_error(exc: RequestError) -> tuple[int, ErrorBody]:
    if isinstance(exc, ThirdPartyConsentError):
        return _consent_error(exc)
    if isinstance(exc, RequestDefinitionConfigurationConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="request_definition_configuration_conflict",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={"reason": exc.reason, "current_revision": exc.current_revision},
        )
    if isinstance(exc, RequestDefinitionNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="request_definition_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"request_key": exc.request_key, "version": exc.version},
        )
    if isinstance(exc, RequestDefinitionVersionNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="request_definition_version_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"version_id": str(exc.version_id)},
        )
    if isinstance(exc, RequestNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="request_not_found",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={"request_id": str(exc.request_id)},
        )
    if isinstance(exc, RequestPartyAuthorityRequired):
        return status.HTTP_403_FORBIDDEN, ErrorBody(
            code="party_authority_required",
            message=str(exc),
            resolution=ErrorResolution.REQUEST_AUTHORITY,
            details={
                "party_id": (
                    str(exc.requester_party_id) if exc.requester_party_id is not None else None
                ),
                "authority_anchor": "requester",
                "scope_key": exc.scope_key,
            },
        )
    if isinstance(exc, RequestPayloadInvalid):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="request_payload_invalid",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"path": exc.path, "reason": exc.reason},
        )
    if isinstance(exc, RequestPartyNotUsable):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="request_party_not_usable",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"party_id": str(exc.party_id)},
        )
    if isinstance(exc, UnsupportedRequestSchema):
        return status.HTTP_500_INTERNAL_SERVER_ERROR, ErrorBody(
            code="request_definition_invalid",
            message="the configured Request definition uses an unsupported schema",
            resolution=ErrorResolution.OPERATOR_INTERVENTION,
            details={"path": exc.path, "keyword": exc.keyword},
        )
    if isinstance(exc, RequestRevisionConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="revision_conflict",
            message="the aggregate changed since it was read",
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={
                "aggregate_kind": "Request",
                "aggregate_id": str(exc.request_id),
                "expected_revision": exc.expected,
                "current_revision": exc.actual,
            },
        )
    if isinstance(exc, RequestNotOpen):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="request_not_open",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={"request_id": str(exc.request_id), "status": exc.status},
        )
    if isinstance(exc, ExternalCorrelationConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="external_correlation_conflict",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={
                "correlation_kind": exc.correlation_kind,
                "provider_key": exc.provider_key,
                "external_key": exc.external_key,
            },
        )
    if isinstance(exc, RequestResultAlreadyRecorded):
        return _conflict("request_result_already_recorded", exc)
    if isinstance(exc, RequestResultRequired):
        return _conflict("request_result_required", exc)
    if isinstance(exc, RequestResultNotDefined):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="request_result_not_defined",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"version_id": str(exc.version_id)},
        )
    if isinstance(exc, RequestDefinitionInactive):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="request_definition_inactive",
            message=str(exc),
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details={"version_id": str(exc.version_id)},
        )
    return status.HTTP_500_INTERNAL_SERVER_ERROR, ErrorBody(
        code="request_error",
        message="the Request command failed",
        resolution=ErrorResolution.OPERATOR_INTERVENTION,
    )


def _conflict(
    code: str,
    exc: RequestResultAlreadyRecorded | RequestResultRequired,
) -> tuple[int, ErrorBody]:
    return status.HTTP_409_CONFLICT, ErrorBody(
        code=code,
        message=str(exc),
        resolution=ErrorResolution.REFRESH_AND_RETRY,
        details={"request_id": str(exc.request_id)},
    )


def _consent_error(exc: ThirdPartyConsentError) -> tuple[int, ErrorBody]:
    if isinstance(exc, ConsentRequestNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="consent_target_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"target_kind": exc.target_kind, "target_id": str(exc.target_id)},
        )
    if isinstance(exc, ConsentHolderProofRequired):
        return status.HTTP_403_FORBIDDEN, ErrorBody(
            code="holder_contact_required",
            message=str(exc),
            resolution=ErrorResolution.REQUEST_AUTHORITY,
        )
    if isinstance(exc, ConsentRequestInvalid):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="consent_request_invalid",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"reason": exc.reason},
        )
    if isinstance(exc, ConsentTargetNotChangeable):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="appointment_not_changeable",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={"reason": exc.reason, "current_revision": exc.current_revision},
        )
    if isinstance(exc, ConsentNotRequired):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="consent_not_required",
            message=str(exc),
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
        )
    if isinstance(exc, ConsentHolderUnreachable):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="holder_unreachable",
            message=str(exc),
            resolution=ErrorResolution.OPERATOR_INTERVENTION,
        )
    if isinstance(exc, ConsentRequestAlreadyLive):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="consent_request_pending",
            message=str(exc),
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
            details={"reservation_id": str(exc.reservation_id)},
        )
    if isinstance(exc, ConsentRequestNotPending):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="consent_request_not_pending",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={"status": exc.status},
        )
    if isinstance(exc, ConsentStaffOnly):
        return status.HTTP_403_FORBIDDEN, ErrorBody(
            code="consent_staff_only",
            message=str(exc),
            resolution=ErrorResolution.REQUEST_AUTHORITY,
            details={"principal_id": str(exc.principal_id)},
        )
    if isinstance(exc, ConsentRequestNotExpired):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="consent_request_not_expired",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={"reason": exc.reason},
        )
    if isinstance(exc, ConsentRevisionConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="revision_conflict",
            message=str(exc),
            resolution=ErrorResolution.REFRESH_AND_RETRY,
            details={
                "aggregate_kind": "ThirdPartyConsentRequest",
                "aggregate_id": str(exc.consent_request_id),
                "expected_revision": exc.expected,
                "current_revision": exc.actual,
            },
        )
    return status.HTTP_409_CONFLICT, ErrorBody(
        code="third_party_consent_conflict", message=str(exc)
    )
