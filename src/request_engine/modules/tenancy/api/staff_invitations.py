"""Canonical tenant invitation administration and pre-tenant recipient acceptance."""

from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Literal, Protocol
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, Security
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from request_engine.modules.tenancy.api.party_registry_dependencies import IdempotencyKey
from request_engine.modules.tenancy.application.commands.staff_invitations import (
    ChangeStaffInvitationCommand,
    CreateStaffInvitationCommand,
    InvitationDeliveryChannel,
    StaffInvitation,
    normalize_invitation_email,
)
from request_engine.modules.tenancy.application.queries.staff_invitation import (
    StaffInvitationPreview,
)
from request_engine.modules.tenancy.application.staff_authority import MAX_STAFF_CAPABILITIES
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorBody, ErrorEnvelope, ErrorResolution
from request_engine.platform.secrets.delivery import (
    RecoveryDeliveryError,
    RecoveryDeliveryRetryable,
)
from request_engine.platform.security.action_proof import ACTION_PROOF_HEADER, parse_action_proof
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.freshness import enforce_step_up
from request_engine.platform.security.http import require_capability
from request_engine.platform.security.subject_http import (
    AuthenticatedHttpSubject,
    HttpSubjectResolver,
)
from request_engine.platform.security.tenant_http import ORGANIZATION_HEADER, TenantContextInvalid


class StaffInvitationCommands(Protocol):
    async def preview(
        self, authenticated: AuthenticatedHttpSubject, invitation_id: UUID, token: str
    ) -> StaffInvitationPreview: ...
    async def list(
        self, actor: ActorContext, *, after: UUID | None, limit: int
    ) -> tuple[StaffInvitation, ...]: ...
    async def get(self, actor: ActorContext, invitation_id: UUID) -> StaffInvitation: ...
    async def create(
        self, actor: ActorContext, command: CreateStaffInvitationCommand
    ) -> StaffInvitation: ...
    async def resend(
        self, actor: ActorContext, command: ChangeStaffInvitationCommand
    ) -> StaffInvitation: ...
    async def revoke(
        self, actor: ActorContext, command: ChangeStaffInvitationCommand
    ) -> StaffInvitation: ...
    async def accept(
        self, authenticated: AuthenticatedHttpSubject, invitation_id: UUID, token: str
    ) -> StaffInvitation: ...


class StaffInvitationCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str | None = Field(
        default=None,
        min_length=3,
        max_length=254,
        description="Required for delivery=email; optional for delivery=link.",
    )
    recipient_phone_e164: str | None = Field(
        default=None,
        min_length=8,
        max_length=32,
        description="Optional recipient phone (E.164 after normalization) for display and "
        "sharing the link; it is not an acceptance proof.",
    )
    intended_capabilities: list[str] = Field(
        default_factory=list,
        max_length=MAX_STAFF_CAPABILITIES,
        description="Optional role applied atomically at acceptance. Requires the inviter to "
        "hold staff.manage_authority and each capability as an active delegable grant "
        "(same ceiling as staff_authority_plan); re-validated at acceptance.",
    )
    provenance_reference: str = Field(min_length=1, max_length=500)
    expires_in_hours: int = Field(default=72, ge=1, le=168)
    delivery: InvitationDeliveryChannel = Field(
        default="email",
        description=(
            "email: Request Engine emails the acceptance link (asynchronous). "
            "link: the response returns acceptance_token/acceptance_url exactly once so the "
            "inviter can share it through any channel (for example WhatsApp); it is never "
            "shown again and only its digest is stored."
        ),
    )

    @field_validator("email")
    @classmethod
    def valid_email(cls, value: str | None) -> str | None:
        return None if value is None else normalize_invitation_email(value)

    @model_validator(mode="after")
    def email_or_link(self) -> "StaffInvitationCreateBody":
        if self.email is None and self.delivery != "link":
            raise ValueError("email is required unless delivery is link")
        return self


class StaffInvitationChangeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    provenance_reference: str = Field(min_length=1, max_length=500)


class StaffInvitationResendBody(StaffInvitationChangeBody):
    delivery: InvitationDeliveryChannel = Field(
        default="email",
        description="Channel of the new proof generation; link returns it once in this response.",
    )


class StaffInvitationAcceptBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=40, max_length=200, repr=False)


class StaffInvitationView(BaseModel):
    invitation_id: UUID
    organization_id: UUID
    email: str | None
    status: str
    generation: int
    revision: int
    expires_at: datetime
    created_at: datetime
    membership_id: UUID | None
    principal_id: UUID | None
    binding_id: UUID | None
    delivery_status: str | None
    delivery_channel: InvitationDeliveryChannel = "email"
    recipient_phone_e164: str | None = None
    intended_capabilities: list[str] = Field(default_factory=list)
    capabilities_outcome: Literal["applied", "dropped"] | None = Field(
        default=None,
        description="After acceptance of an invitation with a role: applied, or dropped when "
        "the inviter no longer held that authority (membership created with no permissions).",
    )
    acceptance_token: str | None = Field(
        default=None,
        description="One-time shareable proof; only in the issuing create/resend response.",
    )
    acceptance_url: str | None = Field(
        default=None,
        description="Console acceptance link carrying the proof in its fragment; issued once.",
    )


class StaffInvitationPreviewView(BaseModel):
    invitation_id: UUID
    organization_id: UUID
    organization_display_name: str
    status: str
    expires_at: datetime
    requires_acceptance_validation: Literal[True] = True


class StaffInvitationPageView(BaseModel):
    items: list[StaffInvitationView]
    next_after: UUID | None


class StaffInvitationParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    after: UUID | None = None
    limit: int = Field(default=50, ge=1, le=100)


def delivery_failure_response(
    exc: RecoveryDeliveryError, *, allow_same_request_retry: bool = False
) -> JSONResponse:
    temporary = allow_same_request_retry and isinstance(exc, RecoveryDeliveryRetryable)
    body = ErrorBody(
        code=(
            "staff_invitation_delivery_temporarily_unavailable"
            if temporary
            else "staff_invitation_delivery_unavailable"
        ),
        message="Staff invitation delivery is unavailable",
        retryable=temporary,
        resolution=(
            ErrorResolution.RETRY_SAME_REQUEST
            if temporary
            else ErrorResolution.OPERATOR_INTERVENTION
        ),
    )
    return JSONResponse(
        status_code=503,
        content=ErrorEnvelope(error=body).model_dump(mode="json"),
        headers={"Cache-Control": "no-store"},
    )


def _issued_view(result: StaffInvitation, status_code: int) -> StaffInvitationView | JSONResponse:
    view = StaffInvitationView(**asdict(result))
    if result.acceptance_token is None:
        return view
    # The one-time proof must not be cached by any intermediary.
    return JSONResponse(
        status_code=status_code,
        content=view.model_dump(mode="json"),
        headers={"Cache-Control": "no-store"},
    )


def create_staff_invitation_router(
    *,
    commands: StaffInvitationCommands,
    authenticated_actor: Callable[[Request], Awaitable[ActorContext]],
    subject_resolver: HttpSubjectResolver | None,
) -> APIRouter:
    router = APIRouter(prefix="/v1/staff/invitations", tags=["staff invitations"])

    async def create(
        body: StaffInvitationCreateBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        action_proof: Annotated[
            str | None,
            Header(
                alias=ACTION_PROOF_HEADER,
                description="Optional single-use passkey approval of exactly this invitation.",
            ),
        ] = None,
    ) -> StaffInvitationView | JSONResponse:
        require_capability(actor, "staff.invite")
        proof = parse_action_proof(action_proof)
        if proof is None:
            enforce_step_up(actor, "staff.invite", now=datetime.now(UTC))
        values = body.model_dump()
        values["intended_capabilities"] = tuple(values["intended_capabilities"])
        try:
            result = await commands.create(
                actor,
                CreateStaffInvitationCommand(
                    **values, idempotency_key=idempotency_key, action_proof=proof
                ),
            )
        except RecoveryDeliveryError as exc:
            return delivery_failure_response(exc, allow_same_request_retry=True)
        return _issued_view(result, 201)

    async def list_invitations(
        params: Annotated[StaffInvitationParams, Query()],
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
    ) -> StaffInvitationPageView:
        require_capability(actor, "staff.read")
        rows = await commands.list(actor, after=params.after, limit=params.limit + 1)
        page = rows[: params.limit]
        response.headers["Cache-Control"] = "no-store"
        return StaffInvitationPageView(
            items=[StaffInvitationView(**asdict(row)) for row in page],
            next_after=page[-1].invitation_id if len(rows) > params.limit else None,
        )

    async def get(
        invitation_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
    ) -> StaffInvitationView:
        require_capability(actor, "staff.read")
        response.headers["Cache-Control"] = "no-store"
        return StaffInvitationView(**asdict(await commands.get(actor, invitation_id)))

    async def resend(
        invitation_id: UUID,
        body: StaffInvitationResendBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> StaffInvitationView | JSONResponse:
        require_capability(actor, "staff.invite")
        enforce_step_up(actor, "staff.invite", now=datetime.now(UTC))
        try:
            result = await commands.resend(
                actor,
                ChangeStaffInvitationCommand(
                    invitation_id=invitation_id,
                    idempotency_key=idempotency_key,
                    **body.model_dump(),
                ),
            )
        except RecoveryDeliveryError as exc:
            return delivery_failure_response(exc, allow_same_request_retry=True)
        return _issued_view(result, 200)

    async def revoke(
        invitation_id: UUID,
        body: StaffInvitationChangeBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> StaffInvitationView | JSONResponse:
        require_capability(actor, "staff.invite")
        enforce_step_up(actor, "staff.invite", now=datetime.now(UTC))
        try:
            result = await commands.revoke(
                actor,
                ChangeStaffInvitationCommand(
                    invitation_id=invitation_id,
                    idempotency_key=idempotency_key,
                    **body.model_dump(),
                ),
            )
        except RecoveryDeliveryError as exc:
            return delivery_failure_response(exc)
        return StaffInvitationView(**asdict(result))

    async def subject(
        request: Request,
        _credential: Annotated[
            HTTPAuthorizationCredentials | None,
            Security(HTTPBearer(scheme_name="NativeSessionBearer", auto_error=False)),
        ],
    ) -> AuthenticatedHttpSubject:
        if request.query_params:
            raise TenantContextInvalid(
                "Invitation recipient operations do not accept query parameters"
            )
        if ORGANIZATION_HEADER in request.headers:
            raise TenantContextInvalid("Invitation acceptance does not accept a tenant selector")
        if subject_resolver is None:
            raise HTTPException(401, "Subject authentication unavailable")
        return await subject_resolver.resolve_subject(request)

    async def accept(
        invitation_id: UUID,
        body: StaffInvitationAcceptBody,
        authenticated: Annotated[AuthenticatedHttpSubject, Depends(subject)],
        response: Response,
    ) -> StaffInvitationView | JSONResponse:
        response.headers["Cache-Control"] = "no-store"
        try:
            result = await commands.accept(authenticated, invitation_id, body.token)
        except RecoveryDeliveryError as exc:
            return delivery_failure_response(exc)
        return StaffInvitationView(**asdict(result))

    async def preview(
        invitation_id: UUID,
        body: StaffInvitationAcceptBody,
        authenticated: Annotated[AuthenticatedHttpSubject, Depends(subject)],
        response: Response,
    ) -> StaffInvitationPreviewView:
        response.headers["Cache-Control"] = "no-store"
        return StaffInvitationPreviewView(
            **asdict(await commands.preview(authenticated, invitation_id, body.token))
        )

    read_errors = {code: {"model": ErrorEnvelope} for code in (401, 403, 404, 422)}
    command_errors = {**read_errors, 409: {"model": ErrorEnvelope}}
    staging_errors = {**command_errors, 503: {"model": ErrorEnvelope}}
    add_capability_route(
        router,
        "",
        create,
        capability="staff.invite",
        methods=["POST"],
        operation_id="staff_invitation_create",
        response_model=StaffInvitationView,
        status_code=201,
        summary="Create an expiring staff invitation (email or shareable link)",
        description="Creates no membership or permissions now; an intended role is applied "
        "only at acceptance after re-validating the inviter's current authority. Requires a "
        "recent authentication (<= 5 min, else 403 reauthentication_required) or an "
        "X-RE-Action-Proof approving exactly this body (403 action_proof_mismatch / "
        "action_proof_invalid). Staging failures return typed 503; "
        "retry temporary failures with the same body and Idempotency-Key. "
        "Email delivery is asynchronous. delivery=link returns acceptance_token and "
        "acceptance_url once (no-store) instead of email; an idempotent replay never returns "
        "them again, so use resend to issue a new link.",
        responses=staging_errors,
    )
    add_capability_route(
        router,
        "",
        list_invitations,
        capability="staff.read",
        methods=["GET"],
        operation_id="staff_invitation_list",
        response_model=StaffInvitationPageView,
        responses=read_errors,
    )
    add_capability_route(
        router,
        "/{invitation_id}",
        get,
        capability="staff.read",
        methods=["GET"],
        operation_id="staff_invitation_get",
        response_model=StaffInvitationView,
        responses=read_errors,
    )
    add_capability_route(
        router,
        "/{invitation_id}:resend",
        resend,
        capability="staff.invite",
        methods=["POST"],
        operation_id="staff_invitation_resend",
        response_model=StaffInvitationView,
        summary="Rotate the pending invitation proof and queue a new generation",
        description="Requires current revision and Idempotency-Key. On temporary staging 503, "
        "retry this same request/key/revision; do not create another resend generation. "
        "delivery=link returns the new proof once and invalidates the previous one.",
        responses=staging_errors,
    )
    add_capability_route(
        router,
        "/{invitation_id}:revoke",
        revoke,
        capability="staff.invite",
        methods=["POST"],
        operation_id="staff_invitation_revoke",
        response_model=StaffInvitationView,
        responses=staging_errors,
    )
    if subject_resolver is not None:
        router.add_api_route(
            "/{invitation_id}:preview",
            preview,
            methods=["POST"],
            operation_id="staff_invitation_preview",
            response_model=StaffInvitationPreviewView,
            summary="Preview an invitation using a native session and proof",
            description="Advisory only; proof belongs in JSON body, never URL/query. "
            "Rejects all query parameters and tenant selectors. Creates no membership or grants.",
            responses={400: {"model": ErrorEnvelope}, **command_errors},
            openapi_extra={
                "x-request-engine-owner": "tenancy",
                "x-request-engine-kind": "query",
                "x-request-engine-idempotency": "none",
                "x-request-engine-authentication": "native-human-subject",
                "x-request-engine-native-session": True,
            },
        )
        router.add_api_route(
            "/{invitation_id}:accept",
            accept,
            methods=["POST"],
            operation_id="staff_invitation_accept",
            response_model=StaffInvitationView,
            summary="Accept an invitation with native authentication and proof possession",
            description="Proof belongs in JSON body, never URL/query. "
            "Rejects query and tenant selectors. Creates membership with zero permissions. "
            "Replays only for the originally accepting identity.",
            responses={400: {"model": ErrorEnvelope}, **staging_errors},
            openapi_extra={
                "x-request-engine-owner": "tenancy",
                "x-request-engine-kind": "command",
                "x-request-engine-idempotency": "subject-bound-acceptance-replay",
                "x-request-engine-authentication": "native-human-subject",
                "x-request-engine-native-session": True,
            },
        )
    return router
