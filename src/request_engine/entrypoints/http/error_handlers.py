"""Global error-handler registration for the process entrypoint."""

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from request_engine.entrypoints.http.errors import (
    action_proof_invalid_handler,
    action_proof_mismatch_handler,
    authentication_required_handler,
    capability_required_handler,
    http_exception_handler,
    idempotency_conflict_handler,
    integrity_error_handler,
    password_work_capacity_exceeded_handler,
    phishing_resistant_auth_required_handler,
    reauthentication_required_handler,
    recent_authentication_required_handler,
    recovery_completion_required_handler,
    render_error_response,
    request_validation_error_handler,
    unexpected_error_handler,
    webauthn_origin_not_allowed_handler,
)
from request_engine.entrypoints.http.native_auth_errors import (
    delegation_resolution_error_handler,
    identity_resolution_error_handler,
    native_authentication_error_handler,
    oidc_authentication_error_handler,
    tenant_context_error_handler,
    workload_authentication_error_handler,
)
from request_engine.entrypoints.http.operational_errors import (
    inbound_contact_invalid_handler,
    operational_authority_required_handler,
    public_contact_validation_error_handler,
)
from request_engine.modules.booking.api import register_terms_input_error_handler
from request_engine.modules.catalog.api import register_input_error_handler
from request_engine.platform.http.errors import (
    ErrorBody,
    ErrorResolution,
    install_validation_error_schema,
)
from request_engine.platform.idempotency.errors import IdempotencyConflict
from request_engine.platform.public_contacts import PublicContactValidationError
from request_engine.platform.security.acting_operator import (
    AgentActingOperatorRelayForbidden,
    OperatorResolutionUnavailable,
)
from request_engine.platform.security.action_proof import ActionProofInvalid, ActionProofMismatch
from request_engine.platform.security.agent_policy import (
    AgentBudgetExceeded,
    AgentPolicyDenied,
    AgentRiskDenied,
)
from request_engine.platform.security.delegation import DelegationResolutionError
from request_engine.platform.security.freshness import (
    PhishingResistantAuthenticationRequired,
    ReauthenticationRequired,
    RecentAuthenticationRequired,
    RecoveryCompletionRequired,
)
from request_engine.platform.security.http import AuthenticationRequired, CapabilityRequired
from request_engine.platform.security.identity_resolution import (
    IdentityBindingPending,
    IdentityBindingRevoked,
    IdentityBindingSuspended,
    IdentityNotBound,
    IdentitySubjectClassMismatch,
    PrincipalProvisioningRequired,
    TenantContextAmbiguous,
    TenantContextRequired,
)
from request_engine.platform.security.inbound_contact import InboundContactInvalid
from request_engine.platform.security.native_auth import NativeAuthenticationError
from request_engine.platform.security.native_http import TenantContextInvalid
from request_engine.platform.security.oidc_auth import OidcAuthenticationRequired
from request_engine.platform.security.operational_authority import OperationalAuthorityRequired
from request_engine.platform.security.password_work import PasswordWorkCapacityExceeded
from request_engine.platform.security.webauthn import WebAuthnOriginNotAllowed
from request_engine.platform.security.workload_auth import WorkloadAuthenticationError


async def operator_resolution_unavailable_handler(_: Request, exc: Exception) -> JSONResponse:
    return render_error_response(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        ErrorBody(
            code="operator_resolution_unavailable",
            message="the deployment does not provide acting-operator resolution",
            resolution=ErrorResolution.RETRY_SAME_REQUEST,
            retryable=True,
        ),
    )


async def agent_acting_operator_relay_forbidden_handler(_: Request, exc: Exception) -> JSONResponse:
    return render_error_response(
        status.HTTP_403_FORBIDDEN,
        ErrorBody(
            code="agent_delegation_required",
            message="agents must use standing authority or an explicit bounded delegation",
            resolution=ErrorResolution.REQUEST_AUTHORITY,
            retryable=False,
        ),
    )


async def agent_policy_denied_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, AgentPolicyDenied):
        raise exc
    return render_error_response(
        status.HTTP_403_FORBIDDEN,
        ErrorBody(
            code="agent_policy_denied",
            message=str(exc),
            resolution=ErrorResolution.REQUEST_AUTHORITY,
            retryable=False,
        ),
    )


async def agent_risk_denied_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, AgentRiskDenied):
        raise exc
    return render_error_response(
        status.HTTP_403_FORBIDDEN,
        ErrorBody(
            code="agent_risk_denied",
            message=str(exc),
            resolution=ErrorResolution.REQUEST_AUTHORITY,
            retryable=False,
        ),
    )


async def agent_budget_exceeded_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, AgentBudgetExceeded):
        raise exc
    return render_error_response(
        status.HTTP_429_TOO_MANY_REQUESTS,
        ErrorBody(
            code="agent_budget_exceeded",
            message=str(exc),
            resolution=ErrorResolution.RETRY_SAME_REQUEST,
            retryable=True,
        ),
    )


def add_technical_error_handlers(app: FastAPI) -> None:
    """Install process-wide technical failures, without broadening business handlers."""
    app.add_exception_handler(Exception, unexpected_error_handler)
    app.add_exception_handler(PasswordWorkCapacityExceeded, password_work_capacity_exceeded_handler)
    install_validation_error_schema(app)


def add_global_error_handlers(app: FastAPI) -> None:
    add_technical_error_handlers(app)
    register_input_error_handler(app)
    register_terms_input_error_handler(app)
    app.add_exception_handler(AuthenticationRequired, authentication_required_handler)
    app.add_exception_handler(NativeAuthenticationError, native_authentication_error_handler)
    app.add_exception_handler(WorkloadAuthenticationError, workload_authentication_error_handler)
    app.add_exception_handler(OidcAuthenticationRequired, oidc_authentication_error_handler)
    app.add_exception_handler(DelegationResolutionError, delegation_resolution_error_handler)
    app.add_exception_handler(TenantContextRequired, tenant_context_error_handler)
    app.add_exception_handler(TenantContextInvalid, tenant_context_error_handler)
    for error_type in (
        IdentityNotBound,
        IdentityBindingPending,
        IdentityBindingSuspended,
        IdentityBindingRevoked,
        TenantContextAmbiguous,
        PrincipalProvisioningRequired,
        IdentitySubjectClassMismatch,
    ):
        app.add_exception_handler(error_type, identity_resolution_error_handler)
    app.add_exception_handler(CapabilityRequired, capability_required_handler)
    app.add_exception_handler(ReauthenticationRequired, reauthentication_required_handler)
    app.add_exception_handler(ActionProofInvalid, action_proof_invalid_handler)
    app.add_exception_handler(ActionProofMismatch, action_proof_mismatch_handler)
    app.add_exception_handler(WebAuthnOriginNotAllowed, webauthn_origin_not_allowed_handler)
    app.add_exception_handler(
        PhishingResistantAuthenticationRequired, phishing_resistant_auth_required_handler
    )
    app.add_exception_handler(RecentAuthenticationRequired, recent_authentication_required_handler)
    app.add_exception_handler(RecoveryCompletionRequired, recovery_completion_required_handler)
    app.add_exception_handler(OperationalAuthorityRequired, operational_authority_required_handler)
    app.add_exception_handler(
        OperatorResolutionUnavailable, operator_resolution_unavailable_handler
    )
    app.add_exception_handler(
        AgentActingOperatorRelayForbidden, agent_acting_operator_relay_forbidden_handler
    )
    app.add_exception_handler(AgentPolicyDenied, agent_policy_denied_handler)
    app.add_exception_handler(AgentRiskDenied, agent_risk_denied_handler)
    app.add_exception_handler(AgentBudgetExceeded, agent_budget_exceeded_handler)
    app.add_exception_handler(PublicContactValidationError, public_contact_validation_error_handler)
    app.add_exception_handler(InboundContactInvalid, inbound_contact_invalid_handler)
    app.add_exception_handler(IdempotencyConflict, idempotency_conflict_handler)
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)
    app.add_exception_handler(HTTPException, http_exception_handler)
    app.add_exception_handler(IntegrityError, integrity_error_handler)
