from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, field_validator

from request_engine.entrypoints.http.native_auth_errors import (
    login_email_error_response,
    native_enrollment_unavailable_response,
    native_identity_input_error_response,
    native_recovery_error_response,
)
from request_engine.entrypoints.http.native_passkey_recovery import (
    register_passkey_recovery_routes,
)
from request_engine.entrypoints.http.native_password_set import register_password_set_routes
from request_engine.entrypoints.http.native_sign_in_code import register_sign_in_code_routes
from request_engine.platform.db.passkey_enrollment_store import PostgresPasskeyEnrollmentStore
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.assurance import AuthenticationAssurance
from request_engine.platform.security.authentication import AuthenticatedSubject
from request_engine.platform.security.freshness import (
    REAUTHENTICATION_WINDOW,
    PhishingResistantAuthenticationRequired,
    ReauthenticationRequired,
    RecentAuthenticationRequired,
    RecoveryCompletionRequired,
    require_recent_admin_authentication,
    require_recent_authentication,
)
from request_engine.platform.security.native_auth import (
    CredentialInvalid,
    NativeAuthenticationError,
    PasskeyUnknown,
    PasswordPolicyViolation,
    normalize_login_handle,
    parse_opaque_token,
)
from request_engine.platform.security.native_http import bearer_token, webauthn_ceremony_origin
from request_engine.platform.security.native_human_auth import (
    NativeEnrollmentUnavailable,
    NativeHumanAuthService,
    NativeIdentityAlreadyExists,
    RecoveryIntentInvalid,
)
from request_engine.platform.security.native_login_email import (
    LoginEmailInvalid,
    LoginEmailNotAllowed,
    LoginEmailUnavailable,
)
from request_engine.platform.security.native_passkey_enrollment import (
    NativePasskeyEnrollmentService,
)
from request_engine.platform.security.native_password_set import NativePasswordSetService
from request_engine.platform.security.native_recovery_addresses import (
    NativeRecoveryAddressDeliveryUnavailable,
    NativeRecoveryAddressInvalid,
    NativeRecoveryAddressService,
)
from request_engine.platform.security.native_session import (
    NativeSessionAuthenticator,
    NativeSessionEvidence,
)
from request_engine.platform.security.native_sign_in_code import NativeSignInCodeService
from request_engine.platform.security.native_webauthn_auth import (
    NativeWebAuthnAuthService,
    WebAuthnCeremonyError,
)
from request_engine.platform.security.native_webauthn_credentials import (
    LastPasskeyRequired,
    NativeWebAuthnCredentialService,
    PasskeyNameInvalid,
    PasskeyNotFound,
    PasskeyReauthenticationRequired,
    PasskeySessionInvalid,
    normalize_friendly_name,
    passkey_label_from_user_agent,
)
from request_engine.platform.security.native_webauthn_login import NativeWebAuthnLoginService
from request_engine.platform.security.recovery_codes import (
    DEFAULT_RECOVERY_COOLDOWN,
    NativeRecoveryCodeService,
    NativeRecoveryReadiness,
    RecoveryCodeInvalid,
    RecoveryCooldownActive,
)
from request_engine.platform.security.webauthn import WebAuthnInputError, public_key_to_json


class NativeEnrollmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login_handle: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=1024, repr=False)
    login_email: str | None = Field(
        default=None,
        max_length=1024,
        description=(
            "Optional login email (ADR 0029): a second name for password sign-in only, "
            "trimmed and case-folded, never verified and never a recovery factor. "
            "422 login_email_invalid, 409 login_email_unavailable (nothing is created)."
        ),
    )

    @field_validator("login_handle")
    @classmethod
    def validate_handle(cls, value: str) -> str:
        return normalize_login_handle(value)


class NativeEnrollmentView(BaseModel):
    native_identity_id: UUID
    identity_authority_id: UUID
    login_handle: str
    login_email: str | None = None


class NativeLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login_handle: str = Field(
        min_length=1,
        max_length=320,
        description=(
            "The login handle, or the account's login email (ADR 0029). Resolved as an "
            "exact handle first, then as a login email; trimmed and case-folded."
        ),
    )
    password: str = Field(min_length=1, max_length=1024, repr=False)

    @field_validator("login_handle")
    @classmethod
    def validate_handle(cls, value: str) -> str:
        return normalize_login_handle(value)


class NativePasswordRotationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login_handle: str = Field(min_length=1, max_length=320)
    current_password: str = Field(min_length=1, max_length=1024, repr=False)
    new_password: str = Field(min_length=1, max_length=1024, repr=False)

    @field_validator("login_handle")
    @classmethod
    def validate_handle(cls, value: str) -> str:
        return normalize_login_handle(value)


class NativeSessionResponse(BaseModel):
    access_token: str = Field(repr=False)
    token_type: str = "Bearer"
    expires_at: datetime


class NativeCredentialRotationResponse(BaseModel):
    credential_id: UUID


class NativePasswordRecoveryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recovery_token: str = Field(min_length=1, max_length=1024, repr=False)
    new_password: str = Field(min_length=1, max_length=1024, repr=False)


class NativeRecoveryCodePasswordResetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recovery_code: str = Field(min_length=16, max_length=256, repr=False)
    new_password: str = Field(min_length=1, max_length=1024, repr=False)


class NativeSessionReauthBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str = Field(min_length=1, max_length=1024, repr=False)


class NativeSessionReauthView(BaseModel):
    authenticated_at: datetime
    reauth_expires_at: datetime


class NativeSessionCurrentView(BaseModel):
    authenticated_at: datetime
    authentication_methods: list[str]
    authentication_assurance: str
    user_verified: bool
    recovery_derived: bool
    recovery_restricted: bool
    freshness_eligible: bool = Field(
        default=True,
        description=(
            "ADR 0027: false when this session's last proof can never count as a recent "
            "confirmation (opened with a WhatsApp code, or with a passkey still in its "
            "waiting period). Confirm with another passkey (step-up) first."
        ),
    )


class NativeRecoveryReadinessView(BaseModel):
    recovery_state: str
    recovery_epoch: int
    last_recovered_at: datetime | None
    last_recovery_method: str | None
    completed_at: datetime | None
    active_code_set: bool
    remaining_codes: int
    active_webauthn_credentials: int
    has_password: bool | None = Field(
        default=None, description="False for a passkey-only account (ADR 0026)."
    )
    verified_recovery_addresses: int | None = Field(
        default=None,
        description="Verified recovery emails; 0 means the account cannot be restored "
        "by email if every passkey is lost.",
    )
    cooldown_until: datetime | None = Field(
        default=None,
        description="While restricted after an emailed recovery: recovery cannot be "
        "completed before this time.",
    )
    login_email: str | None = Field(
        default=None,
        description="Optional login email accepted by password sign-in (ADR 0029); never "
        "verified and never a recovery factor. Null when the account has none.",
    )


class NativeWebAuthnLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login_handle: str | None = Field(default=None, max_length=320)

    @field_validator("login_handle")
    @classmethod
    def validate_handle(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return normalize_login_handle(value)


class NativeWebAuthnOptionsView(BaseModel):
    public_key: dict[str, Any]


class NativeWebAuthnLoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login_handle: str | None = Field(default=None, max_length=320)
    credential: dict[str, Any]

    @field_validator("login_handle")
    @classmethod
    def validate_handle(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return normalize_login_handle(value)


class NativeWebAuthnStepUpBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential: dict[str, Any]


class NativeWebAuthnStepUpView(BaseModel):
    authenticated_at: datetime
    authentication_assurance: str
    user_verified: bool


class NativeWebAuthnRegistrationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential: dict[str, Any]
    # Optional label ("Android · Chrome"); when omitted it is derived from the
    # User-Agent header. Editable later (ADR 0025).
    friendly_name: str | None = Field(default=None, max_length=200)


class NativeWebAuthnCredentialView(BaseModel):
    credential_id: UUID
    name: str | None = Field(description="Owner-chosen label; null when none was recorded.")
    rp_id: str = Field(
        description=(
            "Relying party (browser domain) the passkey belongs to. A passkey works only on "
            "its own domain. Passkeys registered before RP tracking report the default RP."
        )
    )
    created_at: datetime
    last_used_at: datetime | None
    synced: bool = Field(description="The authenticator reports a backed-up (synced) passkey.")
    current_session: bool = Field(description="This session signed in with this passkey.")
    revocable: bool = Field(
        description="False when it is the last passkey of an account without a password."
    )
    action_proofs_from: datetime | None = Field(
        default=None,
        description=(
            "ADR 0027: this passkey was added from a session opened with a WhatsApp code; it "
            "signs in normally but cannot approve actions (action proofs, step-up, recent "
            "confirmation) before this time. Null: no waiting period."
        ),
    )


class NativeWebAuthnCredentialListView(BaseModel):
    credentials: list[NativeWebAuthnCredentialView]


class NativeWebAuthnCredentialRenameBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)


class NativeWebAuthnCredentialRevokedView(BaseModel):
    current_session_revoked: bool = Field(
        description="The calling session had signed in with that passkey and was ended too."
    )


class NativeWebAuthnRegistrationView(BaseModel):
    credential_id: UUID
    action_proofs_from: datetime | None = Field(
        default=None,
        description=(
            "ADR 0027: set when this session was opened with a WhatsApp code only. The new "
            "passkey signs in at once but cannot approve actions or step up before this time, "
            "and a «new access added» WhatsApp notice is queued to the account's number."
        ),
    )


class NativeRecoveryCodesView(BaseModel):
    codes: list[str]


class NativeRecoveryCompletionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str = Field(min_length=1, max_length=1024, repr=False)


class NativeRecoveryAddressCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)


class NativeRecoveryAddressVerifyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verification_token: str = Field(min_length=1, max_length=1024, repr=False)


class NativeRecoveryRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login_handle: str = Field(min_length=1, max_length=320)


class NativeRecoveryAddressView(BaseModel):
    recovery_address_id: UUID
    kind: str
    address: str
    status: str
    revision: int
    verified_at: datetime | None
    created_at: datetime


class NativeRecoveryAddressPreparedView(BaseModel):
    recovery_address_id: UUID
    status: str
    verification_created: bool


def create_native_auth_router(
    *,
    service: NativeHumanAuthService,
    authenticator: NativeSessionAuthenticator,
    identity_authority_id: UUID,
    webauthn_login: NativeWebAuthnLoginService | None = None,
    webauthn_auth: NativeWebAuthnAuthService | None = None,
    recovery_codes: NativeRecoveryCodeService | None = None,
    recovery_addresses: NativeRecoveryAddressService | None = None,
    webauthn_credentials: NativeWebAuthnCredentialService | None = None,
    allow_identity_enrollment: bool = True,
    passkey_enrollment: NativePasskeyEnrollmentService | None = None,
    passkey_store: PostgresPasskeyEnrollmentStore | None = None,
    recovery_cooldown: timedelta = DEFAULT_RECOVERY_COOLDOWN,
    sign_in_codes: NativeSignInCodeService | None = None,
    password_set: NativePasswordSetService | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/auth/native", tags=["Native authentication"])

    async def readiness_view(
        native_identity_id: UUID, readiness: NativeRecoveryReadiness
    ) -> NativeRecoveryReadinessView:
        assert recovery_codes is not None
        methods = (
            None
            if passkey_store is None
            else await passkey_store.sign_in_methods(native_identity_id=native_identity_id)
        )
        return NativeRecoveryReadinessView(
            recovery_state=readiness.recovery_state,
            recovery_epoch=readiness.recovery_epoch,
            last_recovered_at=readiness.last_recovered_at,
            last_recovery_method=readiness.last_recovery_method,
            completed_at=readiness.completed_at,
            active_code_set=readiness.active_code_set,
            remaining_codes=readiness.remaining_codes,
            active_webauthn_credentials=readiness.active_webauthn_credentials,
            has_password=None if methods is None else methods.has_password,
            verified_recovery_addresses=(
                None if methods is None else methods.verified_recovery_addresses
            ),
            cooldown_until=recovery_codes.cooldown_until(readiness),
            login_email=None if methods is None else methods.login_email,
        )

    if (webauthn_login is None) != (webauthn_auth is None):
        raise ValueError("WebAuthn login and step-up must be composed together")

    async def enroll_identity(
        payload: NativeEnrollmentBody,
        response: Response,
    ) -> NativeEnrollmentView | JSONResponse:
        try:
            enrolled = await service.enroll_password_identity(
                identity_authority_id=identity_authority_id,
                login_handle=payload.login_handle,
                password=payload.password,
                login_email=payload.login_email,
            )
        except NativeEnrollmentUnavailable:
            return native_enrollment_unavailable_response()
        except (NativeIdentityAlreadyExists, PasswordPolicyViolation) as exc:
            return native_identity_input_error_response(exc)
        except (LoginEmailInvalid, LoginEmailUnavailable, LoginEmailNotAllowed) as exc:
            return login_email_error_response(exc)
        _prevent_secret_caching(response)
        return NativeEnrollmentView(
            native_identity_id=enrolled.native_identity_id,
            identity_authority_id=identity_authority_id,
            login_handle=enrolled.login_handle,
            login_email=enrolled.login_email,
        )

    async def create_session(
        payload: NativeLoginRequest,
        response: Response,
    ) -> NativeSessionResponse:
        issued = await service.authenticate_password(
            identity_authority_id=identity_authority_id,
            login_handle=payload.login_handle,
            password=payload.password,
        )
        _prevent_secret_caching(response)
        return NativeSessionResponse(
            access_token=issued.raw_token,
            expires_at=issued.expires_at,
        )

    async def revoke_current_session(request: Request, response: Response) -> None:
        raw_token = bearer_token(request)
        parsed = parse_opaque_token(raw_token)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        await service.revoke_session(
            native_identity_id=UUID(subject.subject_id),
            session_id=parsed.token_id,
        )
        _prevent_secret_caching(response)

    async def revoke_all_sessions(request: Request, response: Response) -> None:
        raw_token = bearer_token(request)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        await service.revoke_all_sessions(native_identity_id=UUID(subject.subject_id))
        _prevent_secret_caching(response)

    async def rotate_password(
        payload: NativePasswordRotationRequest,
        response: Response,
    ) -> NativeCredentialRotationResponse | JSONResponse:
        try:
            credential_id = await service.rotate_password(
                identity_authority_id=identity_authority_id,
                login_handle=payload.login_handle,
                current_password=payload.current_password,
                new_password=payload.new_password,
            )
        except PasswordPolicyViolation as exc:
            return native_identity_input_error_response(exc)
        _prevent_secret_caching(response)
        return NativeCredentialRotationResponse(credential_id=credential_id)

    async def recover_password(payload: NativePasswordRecoveryBody) -> Response:
        try:
            await service.consume_recovery(
                raw_token=payload.recovery_token,
                new_password=payload.new_password,
            )
        except PasswordPolicyViolation as exc:
            return native_identity_input_error_response(exc)
        except (RecoveryIntentInvalid, NativeAuthenticationError):
            return native_recovery_error_response()
        response = Response(status_code=status.HTTP_204_NO_CONTENT)
        _prevent_secret_caching(response)
        return response

    async def recover_password_with_code(
        payload: NativeRecoveryCodePasswordResetBody,
    ) -> Response | JSONResponse:
        if recovery_codes is None:
            raise RuntimeError("offline recovery-code reset is not composed")
        try:
            await recovery_codes.recover_password(
                code=payload.recovery_code,
                new_password=payload.new_password,
            )
        except PasswordPolicyViolation as exc:
            return native_identity_input_error_response(exc)
        except RecoveryCodeInvalid:
            return native_recovery_error_response()
        response = Response(status_code=status.HTTP_204_NO_CONTENT)
        _prevent_secret_caching(response)
        return response

    async def reauthenticate_current_session(
        payload: NativeSessionReauthBody,
        request: Request,
        response: Response,
    ) -> NativeSessionReauthView:
        raw_token = bearer_token(request)
        parsed = parse_opaque_token(raw_token)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        if (
            subject.metadata.get("recovery_derived") == "true"
            or subject.metadata.get("recovery_restricted") == "true"
            or subject.metadata.get("authentication_assurance")
            == AuthenticationAssurance.RECOVERY.value
        ):
            raise RecoveryCompletionRequired(
                "complete recovery and sign in before reauthentication"
            )
        authenticated_at = await service.reauthenticate_session(
            session_id=parsed.token_id,
            password=payload.password,
        )
        _prevent_secret_caching(response)
        return NativeSessionReauthView(
            authenticated_at=authenticated_at,
            reauth_expires_at=authenticated_at + REAUTHENTICATION_WINDOW,
        )

    async def read_current_session(
        request: Request,
        response: Response,
    ) -> NativeSessionCurrentView:
        raw_token = bearer_token(request)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        methods = [
            method
            for method in subject.metadata.get("authentication_methods", "").split(",")
            if method
        ]
        _prevent_secret_caching(response)
        return NativeSessionCurrentView(
            authenticated_at=datetime.fromisoformat(subject.metadata["authenticated_at"]),
            authentication_methods=methods,
            authentication_assurance=subject.metadata["authentication_assurance"],
            user_verified=subject.metadata["user_verified"] == "true",
            recovery_derived=subject.metadata["recovery_derived"] == "true",
            recovery_restricted=subject.metadata.get("recovery_restricted") == "true",
            freshness_eligible=subject.metadata.get("freshness_eligible") != "false",
        )

    async def read_recovery_readiness(
        request: Request,
        response: Response,
    ) -> NativeRecoveryReadinessView:
        if recovery_codes is None:
            raise RuntimeError("recovery-code lifecycle is not composed")
        raw_token = bearer_token(request)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        readiness = await recovery_codes.readiness(native_identity_id=UUID(subject.subject_id))
        _prevent_secret_caching(response)
        return await readiness_view(UUID(subject.subject_id), readiness)

    async def complete_recovery(
        request: Request,
        response: Response,
        payload: NativeRecoveryCompletionBody | None = None,
    ) -> NativeRecoveryReadinessView | JSONResponse:
        if recovery_codes is None:
            raise RuntimeError("recovery-code lifecycle is not composed")
        raw_token = bearer_token(request)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        try:
            if payload is not None:
                readiness = await recovery_codes.complete_recovery_with_password(
                    session_id=parse_opaque_token(raw_token).token_id,
                    password=payload.password,
                )
            else:
                _require_recent_phishing_resistant_subject(subject)
                readiness = await recovery_codes.complete_recovery(
                    native_identity_id=UUID(subject.subject_id)
                )
        except RecoveryCooldownActive as exc:
            # ADR 0026: after an emailed recovery the account stays restricted for the
            # cool-down, whatever credential is presented.
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={
                    "error": {
                        "code": "recovery_cooldown_active",
                        "message": (f"recovery cannot be completed before {exc.until.isoformat()}"),
                        "retryable": False,
                        "resolution": "none",
                    }
                },
                headers={"Cache-Control": "no-store"},
            )
        _prevent_secret_caching(response)
        return await readiness_view(UUID(subject.subject_id), readiness)

    async def prepare_recovery_address(
        payload: NativeRecoveryAddressCreateBody,
        request: Request,
        response: Response,
    ) -> NativeRecoveryAddressPreparedView | JSONResponse:
        if recovery_addresses is None:
            raise RuntimeError("verified recovery addresses are not composed")
        raw_token = bearer_token(request)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        _require_recent_admin_subject(subject)
        try:
            prepared = await recovery_addresses.prepare_email(
                native_identity_id=UUID(subject.subject_id),
                address=payload.email,
            )
        except NativeRecoveryAddressInvalid:
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={
                    "error": {
                        "code": "recovery_address_invalid",
                        "message": "the recovery address is invalid",
                        "retryable": False,
                        "resolution": "fix_request",
                    }
                },
                headers={"Cache-Control": "no-store"},
            )
        except NativeRecoveryAddressDeliveryUnavailable:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "error": {
                        "code": "recovery_address_delivery_unavailable",
                        "message": "recovery-address verification delivery is unavailable",
                        "retryable": True,
                        "resolution": "retry_same_request",
                    }
                },
                headers={"Cache-Control": "no-store"},
            )
        _prevent_secret_caching(response)
        return NativeRecoveryAddressPreparedView(
            recovery_address_id=prepared.address_id,
            status=prepared.status,
            verification_created=prepared.verification_created,
        )

    async def list_recovery_addresses(
        request: Request,
        response: Response,
    ) -> list[NativeRecoveryAddressView]:
        if recovery_addresses is None:
            raise RuntimeError("verified recovery addresses are not composed")
        raw_token = bearer_token(request)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        rows = await recovery_addresses.list_for_identity(
            native_identity_id=UUID(subject.subject_id)
        )
        _prevent_secret_caching(response)
        return [
            NativeRecoveryAddressView(
                recovery_address_id=row.address_id,
                kind=row.kind,
                address=row.normalized_address,
                status=row.status,
                revision=row.revision,
                verified_at=row.verified_at,
                created_at=row.created_at,
            )
            for row in rows
        ]

    async def revoke_recovery_address(
        recovery_address_id: UUID,
        request: Request,
        response: Response,
    ) -> None | JSONResponse:
        if recovery_addresses is None:
            raise RuntimeError("verified recovery addresses are not composed")
        raw_token = bearer_token(request)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        _require_recent_admin_subject(subject)
        try:
            await recovery_addresses.revoke(
                native_identity_id=UUID(subject.subject_id),
                address_id=recovery_address_id,
            )
        except NativeRecoveryAddressInvalid:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={
                    "error": {
                        "code": "recovery_address_not_found",
                        "message": "the recovery address is unavailable",
                        "retryable": False,
                        "resolution": "fix_request",
                    }
                },
                headers={"Cache-Control": "no-store"},
            )
        _prevent_secret_caching(response)

    async def verify_recovery_address(
        payload: NativeRecoveryAddressVerifyBody,
    ) -> Response | JSONResponse:
        if recovery_addresses is None:
            raise RuntimeError("verified recovery addresses are not composed")
        try:
            await recovery_addresses.verify(raw_token=payload.verification_token)
        except NativeRecoveryAddressInvalid:
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={
                    "error": {
                        "code": "recovery_address_verification_invalid",
                        "message": "the recovery-address proof is invalid or expired",
                        "retryable": False,
                        "resolution": "reauthenticate",
                    }
                },
                headers={"Cache-Control": "no-store"},
            )
        response = Response(status_code=status.HTTP_204_NO_CONTENT)
        _prevent_secret_caching(response)
        return response

    async def request_verified_channel_recovery(
        payload: NativeRecoveryRequestBody,
    ) -> Response:
        if recovery_addresses is not None:
            await recovery_addresses.request_recovery(
                identity_authority_id=identity_authority_id,
                login_handle=payload.login_handle,
            )
        # Deliberately identical for unknown identities, missing verified
        # destinations and unconfigured/failed delivery.
        response = Response(status_code=status.HTTP_202_ACCEPTED)
        _prevent_secret_caching(response)
        return response

    async def webauthn_registration_options(
        request: Request,
        response: Response,
    ) -> NativeWebAuthnOptionsView:
        assert webauthn_auth is not None
        raw_token = bearer_token(request)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        started = await webauthn_auth.begin_registration(
            native_identity_id=UUID(subject.subject_id),
            origin=webauthn_ceremony_origin(request),
        )
        _prevent_secret_caching(response)
        return NativeWebAuthnOptionsView(public_key=public_key_to_json(dict(started.public_key)))

    async def webauthn_register_current_identity(
        payload: NativeWebAuthnRegistrationBody,
        request: Request,
        response: Response,
    ) -> NativeWebAuthnRegistrationView | JSONResponse:
        assert webauthn_auth is not None
        raw_token = bearer_token(request)
        parsed = parse_opaque_token(raw_token)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        native_identity_id = UUID(subject.subject_id)
        if payload.friendly_name is not None:
            try:
                friendly_name: str | None = normalize_friendly_name(payload.friendly_name)
            except PasskeyNameInvalid:
                return _passkey_error(422, "passkey_name_invalid", "the passkey name is invalid")
        else:
            friendly_name = passkey_label_from_user_agent(request.headers.get("user-agent"))
        try:
            registered = await webauthn_auth.complete_session_registration(
                credential=payload.credential,
                session_id=parsed.token_id,
                native_identity_id=native_identity_id,
                friendly_name=friendly_name,
            )
        except (WebAuthnCeremonyError, WebAuthnInputError) as exc:
            raise CredentialInvalid("native WebAuthn registration was rejected") from exc
        _prevent_secret_caching(response)
        return NativeWebAuthnRegistrationView(
            credential_id=registered.credential_row_id,
            action_proofs_from=registered.action_proofs_from,
        )

    async def list_own_passkeys(
        request: Request, response: Response
    ) -> NativeWebAuthnCredentialListView:
        assert webauthn_credentials is not None
        raw_token = bearer_token(request)
        parsed = parse_opaque_token(raw_token)
        await authenticator.authenticate(NativeSessionEvidence(raw_token))
        rows = await webauthn_credentials.list_own(session_id=parsed.token_id)
        _prevent_secret_caching(response)
        return NativeWebAuthnCredentialListView(
            credentials=[
                NativeWebAuthnCredentialView(
                    credential_id=row.id,
                    name=row.friendly_name,
                    rp_id=row.rp_id or webauthn_credentials.default_rp_id,
                    created_at=row.created_at,
                    last_used_at=row.last_used_at,
                    synced=row.backup_state,
                    current_session=row.signed_in_with,
                    revocable=row.revocable,
                    action_proofs_from=row.action_proofs_from,
                )
                for row in rows
            ]
        )

    async def rename_own_passkey(
        credential_id: UUID,
        payload: NativeWebAuthnCredentialRenameBody,
        request: Request,
    ) -> Response:
        assert webauthn_credentials is not None
        raw_token = bearer_token(request)
        parsed = parse_opaque_token(raw_token)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        _require_recent_native_subject(subject)
        try:
            await webauthn_credentials.rename(
                session_id=parsed.token_id, credential_row_id=credential_id, name=payload.name
            )
        except PasskeyNameInvalid:
            return _passkey_error(422, "passkey_name_invalid", "the passkey name is invalid")
        except PasskeyNotFound:
            return _passkey_error(404, "passkey_not_found", "the passkey is unavailable")
        except PasskeyReauthenticationRequired as exc:
            raise ReauthenticationRequired("recent reauthentication is required") from exc
        except PasskeySessionInvalid as exc:
            raise CredentialInvalid("native session is not usable") from exc
        response = Response(status_code=status.HTTP_204_NO_CONTENT)
        _prevent_secret_caching(response)
        return response

    async def revoke_own_passkey(
        credential_id: UUID,
        request: Request,
        response: Response,
    ) -> NativeWebAuthnCredentialRevokedView | JSONResponse:
        assert webauthn_credentials is not None
        raw_token = bearer_token(request)
        parsed = parse_opaque_token(raw_token)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        _require_recent_native_subject(subject)
        try:
            revoked = await webauthn_credentials.revoke(
                session_id=parsed.token_id, credential_row_id=credential_id
            )
        except PasskeyNotFound:
            return _passkey_error(404, "passkey_not_found", "the passkey is unavailable")
        except LastPasskeyRequired:
            return _passkey_error(
                409,
                "passkey_last_credential",
                "the account has no password; keep at least one passkey",
            )
        except PasskeyReauthenticationRequired as exc:
            raise ReauthenticationRequired("recent reauthentication is required") from exc
        except PasskeySessionInvalid as exc:
            raise CredentialInvalid("native session is not usable") from exc
        _prevent_secret_caching(response)
        return NativeWebAuthnCredentialRevokedView(
            current_session_revoked=revoked.current_session_revoked
        )

    async def issue_current_recovery_codes(
        request: Request,
        response: Response,
    ) -> NativeRecoveryCodesView:
        if recovery_codes is None:
            raise RuntimeError("recovery-code lifecycle is not composed")
        raw_token = bearer_token(request)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        _require_recent_admin_subject(subject)
        codes = await recovery_codes.issue_for_identity(native_identity_id=UUID(subject.subject_id))
        _prevent_secret_caching(response)
        return NativeRecoveryCodesView(codes=list(codes))

    async def webauthn_authentication_options(
        payload: NativeWebAuthnLoginRequest,
        request: Request,
        response: Response,
    ) -> NativeWebAuthnOptionsView:
        assert webauthn_login is not None
        started = await webauthn_login.begin_login(
            identity_authority_id=identity_authority_id,
            login_handle=payload.login_handle,
            origin=webauthn_ceremony_origin(request),
        )
        _prevent_secret_caching(response)
        return NativeWebAuthnOptionsView(public_key=public_key_to_json(dict(started.public_key)))

    async def webauthn_create_session(
        payload: NativeWebAuthnLoginBody,
        response: Response,
    ) -> NativeSessionResponse:
        assert webauthn_login is not None
        try:
            issued = await webauthn_login.complete_login(
                identity_authority_id=identity_authority_id,
                login_handle=payload.login_handle,
                credential=payload.credential,
            )
        except (WebAuthnCeremonyError, WebAuthnInputError) as exc:
            # Usernameless only: with a login handle «unknown» would reveal the handle.
            if (
                isinstance(exc, WebAuthnCeremonyError)
                and exc.code == "webauthn_credential_unknown"
                and payload.login_handle is None
            ):
                raise PasskeyUnknown("the passkey is not registered here") from exc
            raise CredentialInvalid("native WebAuthn authentication was rejected") from exc
        _prevent_secret_caching(response)
        return NativeSessionResponse(
            access_token=issued.raw_token,
            expires_at=issued.expires_at,
        )

    async def webauthn_step_up_options(
        request: Request,
        response: Response,
    ) -> NativeWebAuthnOptionsView:
        assert webauthn_auth is not None
        raw_token = bearer_token(request)
        parsed = parse_opaque_token(raw_token)
        await authenticator.authenticate(NativeSessionEvidence(raw_token))
        started = await webauthn_auth.begin_step_up(
            session_id=parsed.token_id, origin=webauthn_ceremony_origin(request)
        )
        _prevent_secret_caching(response)
        return NativeWebAuthnOptionsView(public_key=public_key_to_json(dict(started.public_key)))

    async def webauthn_step_up(
        payload: NativeWebAuthnStepUpBody,
        request: Request,
        response: Response,
    ) -> NativeWebAuthnStepUpView:
        assert webauthn_auth is not None
        raw_token = bearer_token(request)
        parsed = parse_opaque_token(raw_token)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        try:
            await webauthn_auth.complete_step_up(
                session_id=parsed.token_id,
                native_identity_id=UUID(subject.subject_id),
                credential=payload.credential,
            )
        except (WebAuthnCeremonyError, WebAuthnInputError) as exc:
            raise CredentialInvalid("native WebAuthn step-up was rejected") from exc
        # Re-read the session so the response reflects the trusted post-step-up
        # evidence rather than anything the caller supplied.
        updated = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        _prevent_secret_caching(response)
        return NativeWebAuthnStepUpView(
            authenticated_at=datetime.fromisoformat(updated.metadata["authenticated_at"]),
            authentication_assurance=updated.metadata["authentication_assurance"],
            user_verified=updated.metadata["user_verified"] == "true",
        )

    if allow_identity_enrollment:
        router.add_api_route(
            "/identities",
            enroll_identity,
            methods=["POST"],
            operation_id="nativeIdentityEnroll",
            response_model=NativeEnrollmentView,
            status_code=status.HTTP_201_CREATED,
            summary="Enroll a native human identity without business authority",
            description=(
                "Creates a password identity in the server-configured native authority. "
                "Does not create a Principal, binding, membership, grants or session. "
                "Authenticate separately with POST /auth/native/sessions. Login handles are "
                "trimmed and case-folded; an already enrolled handle returns 409 and never "
                "replaces credentials. Enrollment is not an idempotency-key operation: "
                "after an uncertain response, attempt login before retrying enrollment. "
                "If the configured native authority is unavailable, the deployment returns "
                "503 and an operator must restore it; retrying does not create the identity. "
                "Passwords require at least 12 characters and at most 1024 UTF-8 bytes. "
                "Optional login_email (ADR 0029): validated before any write, attached in the "
                "same transaction; a taken email answers 409 login_email_unavailable and "
                "creates nothing."
            ),
            responses={
                409: {
                    "model": ErrorEnvelope,
                    "description": (
                        "native_identity_already_exists (handle) or login_email_unavailable"
                    ),
                },
                422: {
                    "model": ErrorEnvelope,
                    "description": (
                        "Invalid enrollment input, password_policy_violation or login_email_invalid"
                    ),
                },
                503: {
                    "model": ErrorEnvelope,
                    "description": "Native identity authority unavailable",
                },
            },
        )
    router.add_api_route(
        "/sessions",
        create_session,
        methods=["POST"],
        operation_id="nativeSessionCreate",
        response_model=NativeSessionResponse,
        status_code=status.HTTP_201_CREATED,
        summary="Sign in with a password (login handle or login email)",
        description=(
            "login_handle accepts the login handle or the account's optional login email "
            "(ADR 0029): an exact handle wins, otherwise the login email (case-folded). "
            "Every failure is the same 401 credential_invalid."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Credential invalid or no longer usable"},
            422: {"model": ErrorEnvelope, "description": "Invalid login input"},
        },
    )
    router.add_api_route(
        "/sessions/current",
        revoke_current_session,
        methods=["DELETE"],
        operation_id="nativeSessionRevokeCurrent",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    router.add_api_route(
        "/sessions",
        revoke_all_sessions,
        methods=["DELETE"],
        operation_id="nativeSessionRevokeAll",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    router.add_api_route(
        "/sessions:reauth",
        reauthenticate_current_session,
        methods=["POST"],
        operation_id="nativeSessionReauthenticate",
        response_model=NativeSessionReauthView,
        status_code=status.HTTP_200_OK,
        summary="Prove the current password again for the current native session",
        description=(
            "Verifies the current identity's password and advances the same session's "
            "last_authenticated_at freshness basis with truthful single-factor password "
            "evidence, including sessions initially created using WebAuthn. "
            "Recovery-derived or restricted sessions cannot use this operation. "
            "The session, identity, "
            "credential and authority must all still be active. An invalid "
            "password or unusable session returns the same opaque 401 as the "
            "other native authentication routes."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Session or password is invalid"},
            403: {
                "model": ErrorEnvelope,
                "description": "Explicit recovery completion is required",
            },
            422: {"model": ErrorEnvelope, "description": "Invalid input"},
        },
    )
    router.add_api_route(
        "/sessions/current",
        read_current_session,
        methods=["GET"],
        operation_id="nativeSessionReadCurrent",
        response_model=NativeSessionCurrentView,
        status_code=status.HTTP_200_OK,
        summary="Read the current native session's trusted authentication evidence",
        description=(
            "Returns the caller's own session evidence: proven methods, derived "
            "assurance, user verification, recovery-derived flag and the trusted "
            "authentication time. The session is taken only from the bearer; the "
            "request cannot select a session, identity, assurance or method. "
            "Assurance is derived from the verified ceremony that produced or "
            "refreshed the session, never from the presence of a credential."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Session is invalid or unusable"},
        },
    )
    router.add_api_route(
        "/password",
        rotate_password,
        methods=["PUT"],
        operation_id="nativePasswordRotate",
        response_model=NativeCredentialRotationResponse,
        responses={
            401: {"model": ErrorEnvelope, "description": "Current credential is invalid"},
            422: {"model": ErrorEnvelope, "description": "Invalid input or password policy"},
        },
    )
    router.add_api_route(
        "/password:recover",
        recover_password,
        methods=["POST"],
        operation_id="nativePasswordRecover",
        status_code=status.HTTP_204_NO_CONTENT,
        response_model=None,
        summary="Replace a native password using a one-time recovery proof",
        description=(
            "Consumes an already issued recovery token, replaces the credential and "
            "invalidates existing sessions atomically. Does not issue a new session, "
            "create a binding, restore business grants or reactivate a disabled identity. "
            "The token determines the identity; identity and tenant selectors are not accepted. "
            "This endpoint never issues recovery tokens. After an ambiguous response, "
            "attempt login with the new password instead of blindly retrying the token."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Recovery proof unavailable or invalid"},
            422: {"model": ErrorEnvelope, "description": "Invalid input or password policy"},
        },
    )
    if recovery_codes is not None:
        router.add_api_route(
            "/password:recover-with-code",
            recover_password_with_code,
            methods=["POST"],
            operation_id="nativePasswordRecoverWithRecoveryCode",
            status_code=status.HTTP_204_NO_CONTENT,
            response_model=None,
            summary="Replace a native password using an offline recovery code",
            description=(
                "Consumes one previously issued recovery code and atomically replaces "
                "the owning native identity's password. The code itself identifies the "
                "identity; callers cannot select a user. All active native sessions and "
                "pending recovery intents are revoked. The operation does not require "
                "SMTP, OpenBao/Vault, the previous password or a live WebAuthn credential, "
                "and never returns the previous password or a new session."
            ),
            responses={
                401: {"model": ErrorEnvelope, "description": "Recovery code is invalid or used"},
                422: {"model": ErrorEnvelope, "description": "Invalid input or password policy"},
            },
        )
    if recovery_codes is not None:
        router.add_api_route(
            "/sessions/current/recovery-readiness",
            read_recovery_readiness,
            methods=["GET"],
            operation_id="nativeRecoveryReadinessReadCurrent",
            response_model=NativeRecoveryReadinessView,
            summary="Read recovery readiness for the current native identity",
            responses={401: {"model": ErrorEnvelope, "description": "Session is invalid"}},
        )
        router.add_api_route(
            "/sessions/current/recovery:complete",
            complete_recovery,
            methods=["POST"],
            operation_id="nativeRecoveryCompleteCurrent",
            response_model=NativeRecoveryReadinessView,
            summary="Explicitly complete restricted recovery with a current credential proof",
            description=(
                "Accepts a current password in the optional body, or a recent phishing-resistant "
                "session when no body is supplied. Password completion is bound to the exact "
                "authenticated session and current recovery epoch. Recovery-derived sessions "
                "remain recovery evidence and must sign in normally before administrative work. "
                "It changes only recovery posture and never creates, restores or elevates "
                "Principal authority, bindings, memberships or grants."
            ),
            responses={
                401: {"model": ErrorEnvelope, "description": "Session is invalid"},
                403: {
                    "model": ErrorEnvelope,
                    "description": "Strong recovery completion proof required",
                },
            },
        )
        router.add_api_route(
            "/sessions/current/recovery-codes",
            issue_current_recovery_codes,
            methods=["POST"],
            operation_id="nativeCurrentRecoveryCodesIssue",
            response_model=NativeRecoveryCodesView,
            status_code=status.HTTP_201_CREATED,
            summary="Issue offline recovery codes for the current native identity",
            description=(
                "Requires a recent phishing-resistant session. The authenticated bearer "
                "determines the identity. Plaintext codes are returned once and only "
                "digests are persisted."
            ),
            responses={
                401: {"model": ErrorEnvelope, "description": "Session is invalid"},
                403: {"model": ErrorEnvelope, "description": "Strong recent proof required"},
            },
        )
        router.add_api_route(
            "/sessions/current/recovery-codes:regenerate",
            issue_current_recovery_codes,
            methods=["POST"],
            operation_id="nativeCurrentRecoveryCodesRegenerate",
            response_model=NativeRecoveryCodesView,
            status_code=status.HTTP_201_CREATED,
            summary="Regenerate offline recovery codes for the current native identity",
            responses={
                401: {"model": ErrorEnvelope, "description": "Session is invalid"},
                403: {"model": ErrorEnvelope, "description": "Strong recent proof required"},
            },
        )
    if recovery_addresses is not None:
        router.add_api_route(
            "/sessions/current/recovery-addresses",
            prepare_recovery_address,
            methods=["POST"],
            operation_id="nativeRecoveryAddressPrepareCurrent",
            response_model=NativeRecoveryAddressPreparedView,
            status_code=status.HTTP_202_ACCEPTED,
            responses={
                401: {"model": ErrorEnvelope},
                403: {"model": ErrorEnvelope},
                422: {"model": ErrorEnvelope},
                503: {"model": ErrorEnvelope},
            },
        )
        router.add_api_route(
            "/sessions/current/recovery-addresses",
            list_recovery_addresses,
            methods=["GET"],
            operation_id="nativeRecoveryAddressListCurrent",
            response_model=list[NativeRecoveryAddressView],
            responses={401: {"model": ErrorEnvelope}},
        )
        router.add_api_route(
            "/sessions/current/recovery-addresses/{recovery_address_id}",
            revoke_recovery_address,
            methods=["DELETE"],
            operation_id="nativeRecoveryAddressRevokeCurrent",
            status_code=status.HTTP_204_NO_CONTENT,
            response_model=None,
            responses={
                401: {"model": ErrorEnvelope},
                403: {"model": ErrorEnvelope},
                404: {"model": ErrorEnvelope},
            },
        )
        router.add_api_route(
            "/recovery-addresses:verify",
            verify_recovery_address,
            methods=["POST"],
            operation_id="nativeRecoveryAddressVerify",
            status_code=status.HTTP_204_NO_CONTENT,
            response_model=None,
            responses={401: {"model": ErrorEnvelope}},
        )
        router.add_api_route(
            "/password:request-recovery",
            request_verified_channel_recovery,
            methods=["POST"],
            operation_id="nativePasswordRecoveryRequest",
            status_code=status.HTTP_202_ACCEPTED,
            response_model=None,
            summary="Request account recovery through a pre-verified address",
            description=(
                "Always returns the same result. The request never reveals whether the "
                "login handle exists, has a verified recovery address, or whether delivery "
                "was possible."
            ),
        )
    # ADR 0027: passwordless sign-in on a new device with a code sent to WhatsApp.
    register_sign_in_code_routes(
        router, identity_authority_id=identity_authority_id, service=sign_in_codes
    )
    # ADR 0026: recovery by email that ends in a new passkey (never forced codes).
    register_passkey_recovery_routes(
        router,
        identity_authority_id=identity_authority_id,
        recovery_addresses=recovery_addresses,
        ceremonies=passkey_enrollment,
        completion=passkey_store,
        recovery_cooldown=recovery_cooldown,
    )
    # ADR 0028: an optional password, added only from a recent passkey session.
    set_password = (
        None
        if password_set is None
        else register_password_set_routes(router, authenticator=authenticator, service=password_set)
    )
    if webauthn_credentials is not None:
        _register_passkey_management_routes(
            router, list_own=list_own_passkeys, rename=rename_own_passkey, revoke=revoke_own_passkey
        )
    if webauthn_login is not None:
        _register_webauthn_routes(
            router,
            registration_options=webauthn_registration_options,
            register_current_identity=webauthn_register_current_identity,
            authentication_options=webauthn_authentication_options,
            create_session=webauthn_create_session,
            step_up_options=webauthn_step_up_options,
            step_up=webauthn_step_up,
        )
    # These endpoints actually read a bearer session. Password/proof consumers
    # and login/enrollment remain explicitly public; metadata is not a guard.
    session_endpoints = (
        revoke_current_session,
        revoke_all_sessions,
        reauthenticate_current_session,
        read_current_session,
        read_recovery_readiness,
        complete_recovery,
        issue_current_recovery_codes,
        prepare_recovery_address,
        list_recovery_addresses,
        revoke_recovery_address,
        webauthn_registration_options,
        webauthn_register_current_identity,
        webauthn_step_up_options,
        webauthn_step_up,
        list_own_passkeys,
        rename_own_passkey,
        revoke_own_passkey,
        *(() if set_password is None else (set_password,)),
    )
    for route in router.routes:
        if not isinstance(route, APIRoute):
            continue
        route.openapi_extra = dict(route.openapi_extra or {})
        if route.endpoint in session_endpoints:
            route.openapi_extra["x-request-engine-native-session"] = True
        else:
            route.openapi_extra["security"] = []
    return router


def _register_webauthn_routes(
    router: APIRouter,
    *,
    registration_options: Any,
    register_current_identity: Any,
    authentication_options: Any,
    create_session: Any,
    step_up_options: Any,
    step_up: Any,
) -> None:
    router.add_api_route(
        "/sessions/current/webauthn/registration-options",
        registration_options,
        methods=["POST"],
        operation_id="nativeWebAuthnCurrentRegistrationOptions",
        response_model=NativeWebAuthnOptionsView,
        status_code=status.HTTP_200_OK,
        summary="Begin passkey registration for the current native identity",
        description=(
            "The bearer session determines the identity. The client cannot select another "
            "identity, and the one-time challenge is bound to that identity."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Session is invalid"},
        },
    )
    router.add_api_route(
        "/sessions/current/webauthn/registrations",
        register_current_identity,
        methods=["POST"],
        operation_id="nativeWebAuthnCurrentRegistrationComplete",
        response_model=NativeWebAuthnRegistrationView,
        status_code=status.HTTP_201_CREATED,
        summary="Verify and store a passkey for the current native identity",
        description=(
            "The session must still be active. ADR 0027: when the session was opened with a "
            "WhatsApp sign-in code and nothing else was proven, the passkey is stored with "
            "action_proofs_from = now + REQUEST_ENGINE_NATIVE_RECOVERY_COOLDOWN_HOURS: it "
            "signs in normally but cannot sign action proofs, step up or count as a recent "
            "confirmation before then, and auth.passkey_added is queued to WhatsApp."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Session or ceremony is invalid"},
            422: {"model": ErrorEnvelope, "description": "Invalid WebAuthn input"},
        },
    )
    router.add_api_route(
        "/webauthn/authentication-options",
        authentication_options,
        methods=["POST"],
        operation_id="nativeWebAuthnAuthenticationOptions",
        response_model=NativeWebAuthnOptionsView,
        status_code=status.HTTP_200_OK,
        summary="Begin a native WebAuthn authentication ceremony",
        description=(
            "Returns the same discoverable ceremony for every supplied or omitted "
            "login handle: empty allow-list and an unbound one-time challenge. "
            "No credential identifiers, their lengths or counts are disclosed. "
            "Completion resolves the presented discoverable credential and, when "
            "a handle is supplied, requires that it owns that credential. Legacy "
            "non-discoverable keys must be replaced through password/recovery login "
            "and current-session registration; they are not deleted. The challenge "
            "is single-use and expires; it must be completed with "
            "POST /auth/native/webauthn/sessions."
        ),
        responses={
            422: {"model": ErrorEnvelope, "description": "Invalid input"},
        },
    )
    router.add_api_route(
        "/webauthn/sessions",
        create_session,
        methods=["POST"],
        operation_id="nativeWebAuthnSessionCreate",
        response_model=NativeSessionResponse,
        status_code=status.HTTP_201_CREATED,
        summary="Verify a WebAuthn assertion and issue a native session",
        description=(
            "Verifies the assertion against the one-time challenge, the stored "
            "credential, the relying-party/origin policy and user verification. "
            "When login_handle is omitted, the owning identity is resolved solely "
            "from the presented credential id. Assurance, user verification and "
            "methods are derived only from the verified ceremony and cannot be "
            "supplied by the caller. A successful user-verified assertion issues a "
            "fresh session with PHISHING_RESISTANT assurance."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Assertion or credential is invalid"},
            422: {"model": ErrorEnvelope, "description": "Invalid input"},
        },
    )
    router.add_api_route(
        "/sessions/current/webauthn/step-up-options",
        step_up_options,
        methods=["POST"],
        operation_id="nativeWebAuthnStepUpOptions",
        response_model=NativeWebAuthnOptionsView,
        status_code=status.HTTP_200_OK,
        summary="Begin a WebAuthn step-up for the current native session",
        description=(
            "Returns a bounded step-up challenge bound to the bearer's session. "
            "The session and identity come only from the authenticated bearer; "
            "callers cannot select a target session or identity."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Session is invalid or unusable"},
            422: {"model": ErrorEnvelope, "description": "Invalid input"},
        },
    )
    router.add_api_route(
        "/sessions/current/webauthn/step-up",
        step_up,
        methods=["POST"],
        operation_id="nativeWebAuthnStepUp",
        response_model=NativeWebAuthnStepUpView,
        status_code=status.HTTP_200_OK,
        summary="Complete a WebAuthn step-up for the current native session",
        description=(
            "Verifies a session-bound assertion and raises the session's trusted "
            "authentication evidence. The credential must belong to the session's "
            "native identity, the challenge must belong to the session, and user "
            "verification must be accepted. A recovery-derived session stays "
            "RECOVERY and cannot become phishing-resistant through step-up."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Assertion or credential is invalid"},
            422: {"model": ErrorEnvelope, "description": "Invalid input"},
        },
    )


_PASSKEY_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorEnvelope, "description": "Session is invalid"},
    403: {
        "model": ErrorEnvelope,
        "description": "reauthentication_required: the last proof is older than five minutes",
    },
    404: {"model": ErrorEnvelope, "description": "passkey_not_found"},
}


def _register_passkey_management_routes(
    router: APIRouter, *, list_own: Any, rename: Any, revoke: Any
) -> None:
    router.add_api_route(
        "/sessions/current/webauthn/credentials",
        list_own,
        methods=["GET"],
        operation_id="nativeWebAuthnCurrentCredentialList",
        response_model=NativeWebAuthnCredentialListView,
        summary="List the passkeys of the current native identity",
        description=(
            "Every active passkey of the bearer session's identity (one per phone, computer "
            "or security key), oldest first, with its name, relying party (browser domain), "
            "creation and last-use time. The session is the only selector."
        ),
        responses={401: {"model": ErrorEnvelope, "description": "Session is invalid"}},
    )
    router.add_api_route(
        "/sessions/current/webauthn/credentials/{credential_id}",
        rename,
        methods=["PATCH"],
        operation_id="nativeWebAuthnCurrentCredentialRename",
        status_code=status.HTTP_204_NO_CONTENT,
        response_model=None,
        summary="Rename one of the current identity's passkeys",
        description=(
            "Requires a credential proof (password or passkey) of at most five minutes; "
            "otherwise 403 reauthentication_required. Names are trimmed, 1-64 characters, "
            "without control characters (422 passkey_name_invalid). Recorded as a fact."
        ),
        responses={**_PASSKEY_ERRORS, 422: {"model": ErrorEnvelope}},
    )
    router.add_api_route(
        "/sessions/current/webauthn/credentials/{credential_id}",
        revoke,
        methods=["DELETE"],
        operation_id="nativeWebAuthnCurrentCredentialRevoke",
        response_model=NativeWebAuthnCredentialRevokedView,
        summary="Remove one of the current identity's passkeys",
        description=(
            "Requires a credential proof of at most five minutes (403 "
            "reauthentication_required). Refuses the last passkey of an account without a "
            "password (409 passkey_last_credential). Sessions that signed in with that passkey, "
            "and other sessions proven by a passkey through step-up, are ended; the calling "
            "session survives unless it signed in with that passkey "
            "(current_session_revoked). Recorded as a fact."
        ),
        responses={
            **_PASSKEY_ERRORS,
            409: {"model": ErrorEnvelope, "description": "passkey_last_credential"},
        },
    )


def _passkey_error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "retryable": False,
                "resolution": "fix_request",
            }
        },
        headers={"Cache-Control": "no-store"},
    )


def _require_recent_phishing_resistant_subject(subject: AuthenticatedSubject) -> None:
    assurance = subject.metadata.get("authentication_assurance")
    user_verified = subject.metadata.get("user_verified") == "true"
    recovery_derived = subject.metadata.get("recovery_derived") == "true"
    if (
        recovery_derived
        or assurance != AuthenticationAssurance.PHISHING_RESISTANT.value
        or not user_verified
    ):
        raise PhishingResistantAuthenticationRequired(
            "recent phishing-resistant authentication is required"
        )
    raw_authenticated_at = subject.metadata.get("authenticated_at")
    if subject.metadata.get("freshness_eligible") == "false":
        raw_authenticated_at = None
    if raw_authenticated_at is None:
        raise RecentAuthenticationRequired("recent strong authentication is required")
    try:
        authenticated_at = datetime.fromisoformat(raw_authenticated_at)
    except ValueError as exc:
        raise RecentAuthenticationRequired("recent strong authentication is required") from exc
    if authenticated_at.tzinfo is None:
        raise RecentAuthenticationRequired("recent strong authentication is required")
    if datetime.now(UTC) - authenticated_at > REAUTHENTICATION_WINDOW:
        raise RecentAuthenticationRequired("recent strong authentication is required")


@dataclass(frozen=True, slots=True)
class _NativeSubjectFreshness:
    authentication_assurance: AuthenticationAssurance | None
    user_verified: bool
    recovery_derived: bool
    recovery_restricted: bool
    authenticated_at: datetime | None


def _require_recent_admin_subject(subject: AuthenticatedSubject) -> None:
    metadata = subject.metadata
    try:
        assurance = AuthenticationAssurance(metadata.get("authentication_assurance"))
    except ValueError:
        assurance = None
    authenticated_at = _freshness_basis(metadata)
    require_recent_admin_authentication(
        _NativeSubjectFreshness(
            authentication_assurance=assurance,
            user_verified=metadata.get("user_verified") == "true",
            recovery_derived=metadata.get("recovery_derived") == "true",
            recovery_restricted=metadata.get("recovery_restricted") == "true",
            authenticated_at=authenticated_at,
        ),
        now=datetime.now(UTC),
    )


def _require_recent_native_subject(subject: AuthenticatedSubject) -> None:
    """Any credential proof of at most five minutes (password or passkey), never recovery."""

    metadata = subject.metadata
    try:
        assurance = AuthenticationAssurance(metadata.get("authentication_assurance"))
    except ValueError:
        assurance = None
    authenticated_at = _freshness_basis(metadata)
    require_recent_authentication(
        _NativeSubjectFreshness(
            authentication_assurance=assurance,
            user_verified=metadata.get("user_verified") == "true",
            recovery_derived=metadata.get("recovery_derived") == "true",
            recovery_restricted=metadata.get("recovery_restricted") == "true",
            authenticated_at=authenticated_at,
        ),
        now=datetime.now(UTC),
    )


def _freshness_basis(metadata: Mapping[str, str]) -> datetime | None:
    """The proof time that may count as recent; None when it never may (ADR 0027)."""

    if metadata.get("freshness_eligible") == "false":
        return None
    try:
        return datetime.fromisoformat(metadata.get("authenticated_at", ""))
    except ValueError:
        return None


def _prevent_secret_caching(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
