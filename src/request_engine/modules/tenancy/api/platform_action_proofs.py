"""Passkey approval of one exact platform action (ADR 0024).

Control plane only. Tenancy owns what ``platform.account_invite`` means (the
``platform_account_invitation_create`` body without provenance); the platform owns the
WebAuthn ceremony. Session and native identity come only from the bearer; the Platform
Principal only from the standard platform actor resolution of that same bearer. A tenant
selector is refused by that resolver, and no client field selects any of them.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.tenancy.application.commands.account_invitations import (
    AccountInvitationInvalid,
)
from request_engine.modules.tenancy.application.platform_action_proofs import (
    PLATFORM_ACCOUNT_INVITE_ACTION,
    account_invite_binding,
)
from request_engine.modules.tenancy.domain.account_entitlement import AccountInvitationDelivery
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import PrincipalKind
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
from request_engine.platform.security.platform_context import PlatformActorContext
from request_engine.platform.security.platform_http import require_platform_capability
from request_engine.platform.security.webauthn import WebAuthnInputError, public_key_to_json

_NATIVE_SESSION = "native_session"
_ISSUE_CAPABILITY = "organization.provision"


class PlatformAccountInviteActionBody(BaseModel):
    """Exactly the platform_account_invitation_create body, provenance excluded."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["platform.account_invite"]
    delivery: Literal["email", "shared_code"]
    email: str | None = Field(default=None, min_length=3, max_length=254)
    recipient_phone_e164: str | None = Field(default=None, min_length=8, max_length=32)
    max_organizations: int = Field(default=1, ge=1, le=10)
    expires_in_hours: int = Field(default=72, ge=1, le=168)


class NativeWebAuthnPlatformActionOptionsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: PlatformAccountInviteActionBody


class NativeWebAuthnPlatformActionOptionsView(BaseModel):
    public_key: dict[str, Any]
    action_kind: str
    action_digest: str
    expires_at: datetime


class NativeWebAuthnPlatformActionProofBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    credential: dict[str, Any]


class NativeWebAuthnPlatformActionProofView(BaseModel):
    action_proof: str
    expires_at: datetime
    action_kind: str
    action_digest: str


def create_platform_action_proof_router(
    *,
    authenticator: NativeSessionAuthenticator,
    service: NativeWebAuthnActionProofService,
    platform_actor: Callable[[Request], Awaitable[PlatformActorContext]],
) -> APIRouter:
    router = APIRouter(prefix="/auth/native", tags=["Native authentication"])

    async def session_identity(request: Request) -> tuple[UUID, UUID]:
        raw_token = bearer_token(request)
        session_id = parse_opaque_token(raw_token).token_id
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        return session_id, UUID(subject.subject_id)

    async def action_options(
        body: NativeWebAuthnPlatformActionOptionsBody, request: Request, response: Response
    ) -> NativeWebAuthnPlatformActionOptionsView:
        session_id, identity_id = await session_identity(request)
        actor = await platform_actor(request)
        if (
            actor.principal_kind is not PrincipalKind.HUMAN
            or actor.authentication_method != _NATIVE_SESSION
            or actor.credential_id != str(session_id)
        ):
            raise CredentialInvalid("a platform approval needs the HUMAN native session")
        # The approver must currently hold the authority the invitation will use.
        require_platform_capability(actor, _ISSUE_CAPABILITY)
        action = body.action
        try:
            binding = account_invite_binding(
                actor.principal_id,
                delivery=AccountInvitationDelivery(action.delivery),
                email=action.email,
                recipient_phone_e164=action.recipient_phone_e164,
                max_organizations=action.max_organizations,
                expires_in_hours=action.expires_in_hours,
            )
        except ValueError as exc:
            raise AccountInvitationInvalid(str(exc)) from None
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
        return NativeWebAuthnPlatformActionOptionsView(
            public_key=public_key_to_json(dict(started.public_key)),
            action_kind=binding.kind,
            action_digest=started.action_digest.hex(),
            expires_at=started.expires_at,
        )

    async def action_proof(
        body: NativeWebAuthnPlatformActionProofBody, request: Request, response: Response
    ) -> NativeWebAuthnPlatformActionProofView:
        session_id, identity_id = await session_identity(request)
        try:
            issued = await service.complete(
                session_id=session_id,
                native_identity_id=identity_id,
                credential=body.credential,
                platform_scope=True,
            )
        except (WebAuthnCeremonyError, WebAuthnInputError) as exc:
            raise CredentialInvalid("passkey approval was rejected") from exc
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return NativeWebAuthnPlatformActionProofView(
            action_proof=issued.raw_proof,
            expires_at=issued.expires_at,
            action_kind=issued.action_kind,
            action_digest=issued.action_digest.hex(),
        )

    router.add_api_route(
        "/sessions/current/webauthn/platform-action-options",
        action_options,
        methods=["POST"],
        operation_id="nativeWebAuthnPlatformActionOptions",
        response_model=NativeWebAuthnPlatformActionOptionsView,
        status_code=status.HTTP_200_OK,
        summary="Begin a passkey approval bound to one exact platform action",
        description=(
            "Control plane. Requires the bearer native session of a HUMAN Platform Principal "
            f"holding {_ISSUE_CAPABILITY}; no tenant header. Kind "
            f"{PLATFORM_ACCOUNT_INVITE_ACTION}: the platform_account_invitation_create body "
            "without provenance_reference. The SHA-256 of the canonical action (no "
            "organization, principal, kind, fields) is embedded in the WebAuthn challenge; "
            "user verification is required; single-use, <= 120 seconds, replaces any earlier "
            "pending approval of this session. The relying party is the one allowlisted for "
            "the browser origin (X-RE-WebAuthn-Origin or Origin)."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Session invalid or no passkey"},
            403: {"model": ErrorEnvelope, "description": "Capability or origin refused"},
            422: {
                "model": ErrorEnvelope,
                "description": "Invalid action (account_invitation_invalid)",
            },
        },
    )
    router.add_api_route(
        "/sessions/current/webauthn/platform-action-proofs",
        action_proof,
        methods=["POST"],
        operation_id="nativeWebAuthnPlatformActionProof",
        response_model=NativeWebAuthnPlatformActionProofView,
        status_code=status.HTTP_201_CREATED,
        summary="Verify the platform passkey approval and issue a single-use action proof",
        description=(
            "Completes only platform-scope ceremonies. Returns action_proof once (no-store): "
            "send it as X-RE-Action-Proof on exactly that platform_account_invitation_create "
            "within 120 seconds; it is consumed with the invitation. A successful approval "
            "also counts as a fresh phishing-resistant authentication of the session."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Assertion or ceremony is invalid"},
            422: {"model": ErrorEnvelope, "description": "Invalid input"},
        },
    )
    return router
