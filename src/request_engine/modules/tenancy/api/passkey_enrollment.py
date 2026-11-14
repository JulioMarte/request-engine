"""Passkey-first enrollment for invited owners and invited staff (ADR 0026).

Public routes for people who arrive from an invitation link and have no session yet. The
invitation proof admits a WebAuthn registration ceremony; completing it creates the
person's native identity with a passkey and NO password, and returns their first session.

* Owner account invitation: completion also accepts the invitation and grants the
  entitlement, atomically (same consequence as ``account_invitation_enroll``).
* Staff invitation: completion only creates the identity; the invitation is consumed by
  ``staff_invitation_accept`` with the returned session, as today.

The password routes stay as the fallback for devices without WebAuthn.
"""

import hashlib
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.tenancy.application.commands.account_invitations import (
    AccountEnrollmentUnavailable,
    AccountInvitationInvalid,
    AccountInvitationPasskeyEnrollmentCommands,
    AccountLoginUnavailable,
    AccountPasskeyEnrollmentInvalid,
)
from request_engine.modules.tenancy.application.commands.staff_invitee_enrollment import (
    StaffInviteeEnrollmentUnavailable,
    StaffInviteePasskeyEnrollment,
)
from request_engine.modules.tenancy.domain.account_entitlement import ACCOUNT_ORGANIZATION_CREATE
from request_engine.platform.http.errors import ErrorBody, ErrorEnvelope, ErrorResolution
from request_engine.platform.security.native_auth import normalize_login_handle
from request_engine.platform.security.native_http import webauthn_ceremony_origin
from request_engine.platform.security.native_passkey_enrollment import (
    NativePasskeyEnrollmentService,
    PasskeyEnrollmentInvalid,
    PasskeyEnrollmentProofInvalid,
    PasskeyEnrollmentPurpose,
    PasskeyEnrollmentStarted,
    VerifiedPasskeyEnrollment,
)
from request_engine.platform.security.native_recovery_addresses import (
    NativeRecoveryAddressDeliveryUnavailable,
    NativeRecoveryAddressInvalid,
    NativeRecoveryAddressService,
    normalize_recovery_email,
)
from request_engine.platform.security.native_webauthn_credentials import (
    PasskeyNameInvalid,
    normalize_friendly_name,
    passkey_label_from_user_agent,
)
from request_engine.platform.security.tenant_http import ORGANIZATION_HEADER, TenantContextInvalid
from request_engine.platform.security.webauthn import public_key_to_json

ACCOUNT_PASSKEY_OPTIONS_PATH = "/v1/account-invitations:passkey-options"
ACCOUNT_PASSKEY_ENROLL_PATH = "/v1/account-invitations:enroll-passkey"
STAFF_PASSKEY_OPTIONS_PATH = "/v1/staff/invitations:passkey-options"
STAFF_PASSKEY_ENROLL_PATH = "/v1/staff/invitations:enroll-passkey"

RecoveryEmailStatus = Literal["not_provided", "verification_sent", "delivery_unavailable"]


class _OptionsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    invitation_token: str = Field(min_length=20, max_length=200, repr=False)
    login_handle: str = Field(
        min_length=1,
        max_length=320,
        description="What the person will be known by when signing in (typically the phone).",
    )


class PasskeyEnrollmentOptionsView(BaseModel):
    public_key: dict[str, Any] = Field(
        description="WebAuthn PublicKeyCredentialCreationOptions (base64url fields)."
    )
    enrollment_handle: str = Field(
        repr=False, description="Opaque single-use handle; send it back with the passkey."
    )
    expires_at: datetime


class _EnrollBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    invitation_token: str = Field(min_length=20, max_length=200, repr=False)
    enrollment_handle: str = Field(min_length=20, max_length=400, repr=False)
    credential: dict[str, Any] = Field(description="navigator.credentials.create() result.")
    friendly_name: str | None = Field(
        default=None,
        max_length=200,
        description="Passkey label; derived from the User-Agent when omitted.",
    )
    recovery_email: str | None = Field(
        default=None,
        min_length=3,
        max_length=320,
        description="Optional. Stored unverified; a verification message is sent. Only a "
        "verified address can restore the account.",
    )


class EnrolledSessionView(BaseModel):
    access_token: str = Field(repr=False)
    token_type: str = "Bearer"
    expires_at: datetime
    authentication_assurance: Literal["phishing_resistant"] = "phishing_resistant"
    user_verified: Literal[True] = True


class _EntitlementView(BaseModel):
    entitlement_id: UUID
    entitlement: Literal["account.organization.create"] = ACCOUNT_ORGANIZATION_CREATE
    status: str
    max_organizations: int
    organizations_created: int
    remaining: int


class AccountPasskeyEnrollView(BaseModel):
    invitation_id: UUID
    native_identity_id: UUID
    login_handle: str
    credential_id: UUID
    organization_creation: _EntitlementView
    session: EnrolledSessionView
    recovery_email_status: RecoveryEmailStatus


class StaffPasskeyEnrollView(BaseModel):
    invitation_id: UUID = Field(description="Accept it next with the returned session.")
    native_identity_id: UUID
    login_handle: str
    credential_id: UUID
    session: EnrolledSessionView
    recovery_email_status: RecoveryEmailStatus


def _error(status_code: int, code: str, message: str, *, operator: bool = False) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=ErrorEnvelope(
            error=ErrorBody(
                code=code,
                message=message,
                resolution=(
                    ErrorResolution.OPERATOR_INTERVENTION
                    if operator
                    else ErrorResolution.FIX_REQUEST
                ),
                retryable=False,
            )
        ).model_dump(mode="json"),
        headers={"Cache-Control": "no-store"},
    )


def _ceremony_invalid() -> JSONResponse:
    return _error(
        422,
        "passkey_enrollment_invalid",
        "The passkey step is invalid, expired or already used. Request new options.",
    )


def _login_unavailable() -> JSONResponse:
    return _error(409, "account_login_unavailable", "The login handle is unavailable.")


def _authority_unavailable() -> JSONResponse:
    return _error(
        503,
        "native_enrollment_unavailable",
        "Native identity enrollment is unavailable.",
        operator=True,
    )


def _staff_token(raw_token: str) -> tuple[UUID, bytes] | None:
    """Invitation id and proof digest of a staff acceptance token (``<id>.<secret>``)."""

    invitation_id, separator, secret = raw_token.partition(".")
    try:
        parsed = UUID(invitation_id)
    except ValueError:
        return None
    if not separator or not secret or not 40 <= len(raw_token) <= 200:
        return None
    return parsed, hashlib.sha256(raw_token.encode()).digest()


def _reject_selectors(request: Request) -> None:
    if ORGANIZATION_HEADER in request.headers or request.query_params:
        raise TenantContextInvalid("Invitation enrollment accepts only its JSON body")


def _options_view(started: PasskeyEnrollmentStarted, response: Response) -> Any:
    response.headers["Cache-Control"] = "no-store"
    return PasskeyEnrollmentOptionsView(
        public_key=public_key_to_json(dict(started.public_key)),
        enrollment_handle=started.enrollment_handle,
        expires_at=started.expires_at,
    )


def _session_view(verified: VerifiedPasskeyEnrollment) -> EnrolledSessionView:
    return EnrolledSessionView(
        access_token=verified.session.raw_token, expires_at=verified.session_expires_at
    )


def install_passkey_enrollment_http(
    app: FastAPI,
    *,
    ceremonies: NativePasskeyEnrollmentService,
    account_enrollment: AccountInvitationPasskeyEnrollmentCommands,
    staff_enrollment: StaffInviteePasskeyEnrollment,
    recovery_addresses: NativeRecoveryAddressService | None,
) -> None:
    router = APIRouter(tags=["Passkey-first enrollment"])

    def friendly_name(body: _EnrollBody, request: Request) -> str | None:
        if body.friendly_name is not None:
            return normalize_friendly_name(body.friendly_name)
        return passkey_label_from_user_agent(request.headers.get("user-agent"))

    async def start_recovery_email(
        native_identity_id: UUID, email: str | None
    ) -> RecoveryEmailStatus:
        # After the enrollment committed and outside any lock: a mail problem never
        # undoes the account. The address stays pending until its owner confirms it.
        if email is None:
            return "not_provided"
        if recovery_addresses is None:
            return "delivery_unavailable"
        try:
            await recovery_addresses.prepare_email(
                native_identity_id=native_identity_id, address=email
            )
        except (NativeRecoveryAddressDeliveryUnavailable, NativeRecoveryAddressInvalid):
            return "delivery_unavailable"
        return "verification_sent"

    async def account_options(body: _OptionsBody, request: Request, response: Response) -> Any:
        _reject_selectors(request)
        try:
            login = normalize_login_handle(body.login_handle)
        except ValueError:
            return _error(422, "account_invitation_invalid", "The login handle is invalid.")
        try:
            started = await ceremonies.begin_for_invitation(
                purpose=PasskeyEnrollmentPurpose.ACCOUNT_INVITATION,
                binding_digest=hashlib.sha256(body.invitation_token.encode("utf-8")).digest(),
                reference_id=None,
                login_handle=login,
                origin=webauthn_ceremony_origin(request),
            )
        except PasskeyEnrollmentProofInvalid:
            raise AccountInvitationInvalid("invitation is invalid") from None
        return _options_view(started, response)

    async def account_enroll(body: _EnrollBody, request: Request, response: Response) -> Any:
        _reject_selectors(request)
        try:
            email = (
                None
                if body.recovery_email is None
                else normalize_recovery_email(body.recovery_email)
            )
        except NativeRecoveryAddressInvalid:
            return _error(422, "recovery_address_invalid", "The recovery email is invalid.")
        try:
            verified = await ceremonies.verify(
                purpose=PasskeyEnrollmentPurpose.ACCOUNT_INVITATION,
                binding_digest=hashlib.sha256(body.invitation_token.encode("utf-8")).digest(),
                enrollment_handle=body.enrollment_handle,
                credential=body.credential,
                friendly_name=friendly_name(body, request),
            )
        except PasskeyNameInvalid:
            return _error(422, "passkey_name_invalid", "The passkey name is invalid.")
        except PasskeyEnrollmentInvalid:
            return _ceremony_invalid()
        result = await account_enrollment.enroll_with_passkey(
            raw_token=body.invitation_token, verified=verified
        )
        email_status = await start_recovery_email(result.native_identity_id, email)
        response.headers["Cache-Control"] = "no-store"
        return AccountPasskeyEnrollView(
            invitation_id=result.invitation_id,
            native_identity_id=result.native_identity_id,
            login_handle=result.login_handle,
            credential_id=verified.credential_row_id,
            organization_creation=_EntitlementView(
                entitlement_id=result.entitlement_id,
                status="active",
                max_organizations=result.max_organizations,
                organizations_created=0,
                remaining=result.max_organizations,
            ),
            session=_session_view(verified),
            recovery_email_status=email_status,
        )

    async def staff_options(body: _OptionsBody, request: Request, response: Response) -> Any:
        _reject_selectors(request)
        proof = _staff_token(body.invitation_token)
        try:
            login = normalize_login_handle(body.login_handle)
        except ValueError:
            login = None
        if proof is None or login is None:
            return _error(422, "staff_invitation_invalid", "The invitation is invalid.")
        try:
            started = await ceremonies.begin_for_invitation(
                purpose=PasskeyEnrollmentPurpose.STAFF_INVITATION,
                binding_digest=proof[1],
                reference_id=proof[0],
                login_handle=login,
                origin=webauthn_ceremony_origin(request),
            )
        except PasskeyEnrollmentProofInvalid:
            return _error(422, "staff_invitation_invalid", "The invitation is invalid.")
        return _options_view(started, response)

    async def staff_enroll(body: _EnrollBody, request: Request, response: Response) -> Any:
        _reject_selectors(request)
        proof = _staff_token(body.invitation_token)
        if proof is None:
            return _error(422, "staff_invitation_invalid", "The invitation is invalid.")
        try:
            email = (
                None
                if body.recovery_email is None
                else normalize_recovery_email(body.recovery_email)
            )
        except NativeRecoveryAddressInvalid:
            return _error(422, "recovery_address_invalid", "The recovery email is invalid.")
        try:
            verified = await ceremonies.verify(
                purpose=PasskeyEnrollmentPurpose.STAFF_INVITATION,
                binding_digest=proof[1],
                enrollment_handle=body.enrollment_handle,
                credential=body.credential,
                friendly_name=friendly_name(body, request),
            )
            native_identity_id = await staff_enrollment.enroll_staff_invitee(verified)
        except PasskeyNameInvalid:
            return _error(422, "passkey_name_invalid", "The passkey name is invalid.")
        except PasskeyEnrollmentInvalid:
            return _ceremony_invalid()
        except PasskeyEnrollmentProofInvalid:
            return _error(422, "staff_invitation_invalid", "The invitation is invalid.")
        except StaffInviteeEnrollmentUnavailable as exc:
            return _login_unavailable() if exc.login_taken else _authority_unavailable()
        email_status = await start_recovery_email(native_identity_id, email)
        response.headers["Cache-Control"] = "no-store"
        return StaffPasskeyEnrollView(
            invitation_id=proof[0],
            native_identity_id=native_identity_id,
            login_handle=verified.login_handle or "",
            credential_id=verified.credential_row_id,
            session=_session_view(verified),
            recovery_email_status=email_status,
        )

    async def account_error(_: Request, exc: Exception) -> JSONResponse:
        if isinstance(exc, AccountPasskeyEnrollmentInvalid):
            return _ceremony_invalid()
        if isinstance(exc, AccountLoginUnavailable):
            return _login_unavailable()
        if isinstance(exc, AccountEnrollmentUnavailable):
            return _authority_unavailable()
        raise exc

    errors: dict[int | str, dict[str, Any]] = {
        code: {"model": ErrorEnvelope} for code in (400, 403, 409, 422, 429, 503)
    }
    extra = {
        "x-request-engine-owner": "tenancy",
        "x-request-engine-kind": "command",
    }
    router.add_api_route(
        ACCOUNT_PASSKEY_OPTIONS_PATH,
        account_options,
        methods=["POST"],
        operation_id="account_invitation_passkey_options",
        response_model=PasskeyEnrollmentOptionsView,
        summary="Begin creating your owner account with a passkey instead of a password",
        description="Public, rate-limited as an authentication attempt. Requires a pending "
        "owner account invitation code; unknown, expired, revoked and used codes are "
        "indistinguishable (422 account_invitation_invalid). Returns WebAuthn creation "
        "options (user verification required: fingerprint, face or the device PIN/pattern; "
        "discoverable credential; relying party of X-RE-WebAuthn-Origin or Origin, 403 "
        "webauthn_origin_not_allowed when unlisted) and a single-use enrollment handle valid "
        "for five minutes. Asking again replaces the previous handle. Nothing is created.",
        responses=errors,
        openapi_extra={
            **extra,
            "x-request-engine-idempotency": "none",
            "x-request-engine-authentication": "invitation-code",
        },
    )
    router.add_api_route(
        ACCOUNT_PASSKEY_ENROLL_PATH,
        account_enroll,
        methods=["POST"],
        operation_id="account_invitation_enroll_passkey",
        status_code=201,
        response_model=AccountPasskeyEnrollView,
        summary="Create your owner account with a passkey and no password",
        description="Public, rate-limited as an authentication attempt. Verifies the passkey "
        "against the enrollment handle and, in one transaction, creates the native identity "
        "(no password), stores the passkey, accepts the invitation, grants the organization "
        "entitlement and opens a phishing-resistant, user-verified session. A rejected, "
        "expired or replayed handle is 422 passkey_enrollment_invalid and leaves the "
        "invitation pending; a used or invalid code is 422 account_invitation_invalid; a "
        "taken login handle is 409 account_login_unavailable. recovery_email is optional: it "
        "is stored unverified and a verification message is sent after the account exists "
        "(recovery_email_status). After an uncertain response, sign in with the passkey "
        "before retrying.",
        responses=errors,
        openapi_extra={
            **extra,
            "x-request-engine-idempotency": "single-use-invitation-code",
            "x-request-engine-authentication": "invitation-code",
        },
    )
    router.add_api_route(
        STAFF_PASSKEY_OPTIONS_PATH,
        staff_options,
        methods=["POST"],
        operation_id="staff_invitation_passkey_options",
        response_model=PasskeyEnrollmentOptionsView,
        summary="Begin creating your identity with a passkey from a staff invitation",
        description="Public, rate-limited as an authentication attempt. Requires the proof of "
        "a pending staff invitation in the JSON body (never URL/query); any other state is "
        "422 staff_invitation_invalid. Same WebAuthn options and handle rules as "
        "account_invitation_passkey_options. Nothing is created and the invitation is not "
        "consumed.",
        responses=errors,
        openapi_extra={
            **extra,
            "x-request-engine-idempotency": "none",
            "x-request-engine-authentication": "staff-invitation-proof",
        },
    )
    router.add_api_route(
        STAFF_PASSKEY_ENROLL_PATH,
        staff_enroll,
        methods=["POST"],
        operation_id="staff_invitation_enroll_passkey",
        status_code=201,
        response_model=StaffPasskeyEnrollView,
        summary="Create your identity with a passkey and no password, then accept",
        description="Public, rate-limited as an authentication attempt. Creates the invitee's "
        "native identity (no password) with its first passkey and a phishing-resistant, "
        "user-verified session, atomically. It creates no Principal, membership or grant and "
        "does not consume the invitation: call staff_invitation_accept next with the returned "
        "session and the same proof. Errors as account_invitation_enroll_passkey, with 422 "
        "staff_invitation_invalid for the proof.",
        responses=errors,
        openapi_extra={
            **extra,
            "x-request-engine-idempotency": "single-use-enrollment-handle",
            "x-request-engine-authentication": "staff-invitation-proof",
        },
    )
    for error in (
        AccountPasskeyEnrollmentInvalid,
        AccountLoginUnavailable,
        AccountEnrollmentUnavailable,
    ):
        app.add_exception_handler(error, account_error)
    app.include_router(router)
