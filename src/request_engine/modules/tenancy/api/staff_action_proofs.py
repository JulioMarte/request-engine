"""Passkey approval of one exact staff action (ADR 0023).

Tenancy owns what a staff action means (its HTTP shape and canonical binding); the
platform owns the WebAuthn ceremony. The session and native identity come only from
the bearer; organization and principal only from the standard tenant actor resolution
of that same bearer. The client never selects any of them.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.tenancy.application.commands.staff_invitations import (
    InvitationDeliveryChannel,
)
from request_engine.modules.tenancy.application.errors import StaffMembershipInputInvalid
from request_engine.modules.tenancy.application.staff_action_proofs import (
    invite_binding,
    manage_authority_binding,
)
from request_engine.modules.tenancy.application.staff_authority import MAX_STAFF_CAPABILITIES
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.action_proof import ActionBinding
from request_engine.platform.security.context import ActorContext, PrincipalKind
from request_engine.platform.security.http import require_capability
from request_engine.platform.security.native_auth import CredentialInvalid, parse_opaque_token
from request_engine.platform.security.native_http import bearer_token, webauthn_ceremony_origin
from request_engine.platform.security.native_session import (
    NativeSessionAuthenticator,
    NativeSessionEvidence,
)
from request_engine.platform.security.native_webauthn_action import (
    NativeWebAuthnActionProofService,
)
from request_engine.platform.security.native_webauthn_auth import WebAuthnCeremonyError
from request_engine.platform.security.tenant_http import TenantContextInvalid
from request_engine.platform.security.webauthn import WebAuthnInputError, public_key_to_json


class StaffManageAuthorityActionBody(BaseModel):
    """Exactly the body fields of staff_manage_authority (provenance excluded)."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["staff.manage_authority"]
    membership_id: UUID
    expected_authority_revision: int = Field(ge=1)
    desired_capabilities: list[str] = Field(max_length=MAX_STAFF_CAPABILITIES)


class StaffInviteActionBody(BaseModel):
    """Exactly the body of staff_invitation_create."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["staff.invite"]
    email: str | None = Field(default=None, min_length=3, max_length=254)
    recipient_phone_e164: str | None = Field(default=None, min_length=8, max_length=32)
    delivery: InvitationDeliveryChannel = "email"
    expires_in_hours: int = Field(default=72, ge=1, le=168)
    provenance_reference: str = Field(min_length=1, max_length=500)
    intended_capabilities: list[str] = Field(
        default_factory=list, max_length=MAX_STAFF_CAPABILITIES
    )


StaffActionBody = Annotated[
    StaffManageAuthorityActionBody | StaffInviteActionBody, Field(discriminator="kind")
]


def staff_action_binding(
    actor: ActorContext, action: StaffManageAuthorityActionBody | StaffInviteActionBody
) -> ActionBinding:
    """Canonicalize through the same application functions the commands use."""

    try:
        if isinstance(action, StaffManageAuthorityActionBody):
            return manage_authority_binding(
                actor,
                membership_id=action.membership_id,
                expected_authority_revision=action.expected_authority_revision,
                desired_capabilities=action.desired_capabilities,
            )
        return invite_binding(
            actor,
            email=action.email,
            recipient_phone_e164=action.recipient_phone_e164,
            delivery=action.delivery,
            expires_in_hours=action.expires_in_hours,
            provenance_reference=action.provenance_reference,
            intended_capabilities=action.intended_capabilities,
        )
    except ValueError as exc:
        raise StaffMembershipInputInvalid(str(exc)) from None


_NATIVE_SESSION = "native_session"


class NativeWebAuthnActionOptionsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    organization_id: UUID
    action: StaffActionBody


class NativeWebAuthnActionOptionsView(BaseModel):
    public_key: dict[str, Any]
    action_kind: str
    action_digest: str
    expires_at: datetime


class NativeWebAuthnActionProofBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    credential: dict[str, Any]


class NativeWebAuthnActionProofView(BaseModel):
    action_proof: str
    expires_at: datetime
    organization_id: UUID
    action_kind: str
    action_digest: str


def create_native_action_proof_router(
    *,
    authenticator: NativeSessionAuthenticator,
    service: NativeWebAuthnActionProofService,
    tenant_actor: Callable[[Request], Awaitable[ActorContext]],
) -> APIRouter:
    router = APIRouter(prefix="/auth/native", tags=["Native authentication"])

    async def session_identity(request: Request) -> tuple[UUID, UUID]:
        raw_token = bearer_token(request)
        session_id = parse_opaque_token(raw_token).token_id
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        return session_id, UUID(subject.subject_id)

    async def action_options(
        body: NativeWebAuthnActionOptionsBody, request: Request, response: Response
    ) -> NativeWebAuthnActionOptionsView:
        session_id, identity_id = await session_identity(request)
        actor = await tenant_actor(request)
        if actor.organization_id != body.organization_id:
            raise TenantContextInvalid("organization_id must equal the tenant header")
        if (
            actor.principal_kind is not PrincipalKind.HUMAN
            or actor.authentication_method != _NATIVE_SESSION
            or actor.credential_id != str(session_id)
        ):
            raise CredentialInvalid("an action approval needs the HUMAN native session")
        binding = staff_action_binding(actor, body.action)
        # The approver must currently hold the authority the action will use.
        require_capability(actor, binding.kind)
        try:
            started = await service.begin(
                session_id=session_id,
                native_identity_id=identity_id,
                binding=binding,
                origin=webauthn_ceremony_origin(request),
            )
        except WebAuthnCeremonyError as exc:
            raise CredentialInvalid("passkey approval could not start") from exc
        response.headers["Cache-Control"] = "no-store"
        return NativeWebAuthnActionOptionsView(
            public_key=public_key_to_json(dict(started.public_key)),
            action_kind=binding.kind,
            action_digest=started.action_digest.hex(),
            expires_at=started.expires_at,
        )

    async def action_proof(
        body: NativeWebAuthnActionProofBody, request: Request, response: Response
    ) -> NativeWebAuthnActionProofView:
        session_id, identity_id = await session_identity(request)
        try:
            issued = await service.complete(
                session_id=session_id, native_identity_id=identity_id, credential=body.credential
            )
        except (WebAuthnCeremonyError, WebAuthnInputError) as exc:
            raise CredentialInvalid("passkey approval was rejected") from exc
        if issued.organization_id is None:  # excluded by the tenant-scope completion
            raise CredentialInvalid("passkey approval was rejected")
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return NativeWebAuthnActionProofView(
            action_proof=issued.raw_proof,
            expires_at=issued.expires_at,
            organization_id=issued.organization_id,
            action_kind=issued.action_kind,
            action_digest=issued.action_digest.hex(),
        )

    router.add_api_route(
        "/sessions/current/webauthn/action-options",
        action_options,
        methods=["POST"],
        operation_id="nativeWebAuthnActionOptions",
        response_model=NativeWebAuthnActionOptionsView,
        status_code=status.HTTP_200_OK,
        summary="Begin a passkey approval bound to one exact staff action",
        description=(
            "Requires the bearer native session and the X-RE-Organization-ID header equal to "
            "organization_id. The action is canonicalized by its owner and its SHA-256 digest "
            "(organization, principal, kind, fields) is embedded in the WebAuthn challenge, so "
            "the passkey signs the action itself. User verification is required. The "
            "challenge is single-use, expires within 120 seconds and replaces any earlier "
            "pending approval of this session. Kinds: staff.manage_authority (fields of "
            "staff_manage_authority without provenance_reference) and staff.invite (the "
            "staff_invitation_create body)."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Session invalid or no passkey"},
            403: {"model": ErrorEnvelope, "description": "Capability required"},
            422: {"model": ErrorEnvelope, "description": "Invalid action"},
        },
    )
    router.add_api_route(
        "/sessions/current/webauthn/action-proofs",
        action_proof,
        methods=["POST"],
        operation_id="nativeWebAuthnActionProof",
        response_model=NativeWebAuthnActionProofView,
        status_code=status.HTTP_201_CREATED,
        summary="Verify the passkey approval and issue a single-use action proof",
        description=(
            "Verifies the assertion like a step-up (same relying party/origin, credential of "
            "the session identity, user verification) and checks the signed action digest. "
            "Returns action_proof once (no-store): send it as X-RE-Action-Proof on exactly "
            "that command within 120 seconds; it is consumed with the change. A successful "
            "approval also counts as a fresh phishing-resistant authentication of the session."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Assertion or ceremony is invalid"},
            422: {"model": ErrorEnvelope, "description": "Invalid input"},
        },
    )
    return router
