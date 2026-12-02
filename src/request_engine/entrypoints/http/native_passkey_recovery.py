"""Account recovery by email that ends in a new passkey (ADR 0026).

    recovery:start            neutral request; an emailed, single-use proof if a verified
                              recovery email exists
    recovery:passkey-options  the proof admits ONE thing: a passkey registration ceremony
    recovery:passkey          consumes the proof, registers the passkey, ends every earlier
                              session and opens a session of the recovered account

The emailed proof is not a session: it cannot read or change anything. The session opened at
the end belongs to a recovery-restricted identity, so authority-changing operations stay
refused until the cool-down ends and recovery is completed explicitly.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal, Protocol
from uuid import UUID

from fastapi import APIRouter, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from request_engine.entrypoints.http.native_auth_errors import native_recovery_error_response
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.native_auth import normalize_login_handle
from request_engine.platform.security.native_http import webauthn_ceremony_origin
from request_engine.platform.security.native_passkey_enrollment import (
    NativePasskeyEnrollmentService,
    PasskeyEnrollmentInvalid,
    PasskeyEnrollmentProofInvalid,
    PasskeyEnrollmentPurpose,
    VerifiedPasskeyEnrollment,
    parse_recovery_proof,
)
from request_engine.platform.security.native_recovery_addresses import (
    NativeRecoveryAddressService,
)
from request_engine.platform.security.native_webauthn_credentials import (
    PasskeyNameInvalid,
    normalize_friendly_name,
    passkey_label_from_user_agent,
)
from request_engine.platform.security.webauthn import public_key_to_json


class RecoveredIdentity(Protocol):
    @property
    def native_identity_id(self) -> UUID: ...
    @property
    def login_handle(self) -> str: ...
    @property
    def recovered_at(self) -> datetime: ...
    @property
    def recovery_fact_id(self) -> UUID: ...


class PasskeyRecoveryCompletion(Protocol):
    async def recover(
        self, *, recovery_id: UUID, verified: VerifiedPasskeyEnrollment
    ) -> RecoveredIdentity: ...


class NativeRecoveryStartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login_handle: str | None = Field(default=None, min_length=1, max_length=320)
    email: str | None = Field(default=None, min_length=3, max_length=320)

    @model_validator(mode="after")
    def exactly_one(self) -> NativeRecoveryStartBody:
        if (self.login_handle is None) == (self.email is None):
            raise ValueError("provide exactly one of login_handle or email")
        return self


class NativeRecoveryPasskeyOptionsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recovery_token: str = Field(min_length=1, max_length=1024, repr=False)


class NativeRecoveryPasskeyOptionsView(BaseModel):
    public_key: dict[str, Any]
    enrollment_handle: str = Field(repr=False)
    expires_at: datetime


class NativeRecoveryPasskeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recovery_token: str = Field(min_length=1, max_length=1024, repr=False)
    enrollment_handle: str = Field(min_length=20, max_length=400, repr=False)
    credential: dict[str, Any]
    friendly_name: str | None = Field(default=None, max_length=200)


class NativeRecoveryPasskeyView(BaseModel):
    access_token: str = Field(repr=False)
    token_type: str = "Bearer"
    expires_at: datetime
    credential_id: UUID
    native_identity_id: UUID
    login_handle: str = Field(
        description="The recovered account's login handle, so the caller can notify its "
        "owner through another channel."
    )
    recovered_at: datetime
    recovery_fact_id: UUID = Field(description="Durable, immutable «account recovered» fact.")
    recovery_method: Literal["email_passkey"] = "email_passkey"
    recovery_restricted: Literal[True] = True
    restricted_until: datetime = Field(
        description="Authority-changing operations stay refused at least until this time; "
        "then complete recovery with nativeRecoveryCompleteCurrent."
    )


def _error(status_code: int, code: str, message: str) -> JSONResponse:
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


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def register_passkey_recovery_routes(
    router: APIRouter,
    *,
    identity_authority_id: UUID,
    recovery_addresses: NativeRecoveryAddressService | None,
    ceremonies: NativePasskeyEnrollmentService | None,
    completion: PasskeyRecoveryCompletion | None,
    recovery_cooldown: timedelta,
) -> None:
    async def start(payload: NativeRecoveryStartBody) -> Response:
        if recovery_addresses is not None:
            if payload.email is not None:
                await recovery_addresses.request_recovery_by_email(
                    identity_authority_id=identity_authority_id, email=payload.email
                )
            elif payload.login_handle is not None:
                try:
                    handle: str | None = normalize_login_handle(payload.login_handle)
                except ValueError:
                    handle = None
                if handle is not None:
                    await recovery_addresses.request_recovery(
                        identity_authority_id=identity_authority_id, login_handle=handle
                    )
        # Identical for unknown accounts, accounts without a verified email, repeated
        # requests inside the per-account minute and unavailable delivery.
        response = Response(status_code=status.HTTP_202_ACCEPTED)
        _no_store(response)
        return response

    router.add_api_route(
        "/recovery:start",
        start,
        methods=["POST"],
        operation_id="nativeRecoveryStart",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=None,
        summary="Ask for an account recovery message (always the same answer)",
        description=(
            "Accepts exactly one of login_handle or email (a verified recovery email). "
            "Always returns 202 with an empty body: it never reveals whether the account "
            "exists, has a verified recovery email or whether a message was sent. When a "
            "verified email exists, a worker sends it a single-use proof valid for 15 "
            "minutes; at most one message per account per minute and one pending request "
            "at a time. Database-only work in the request path; rate-limited as an "
            "authentication attempt. Nothing about the account changes until the proof is "
            "used."
        ),
        responses={422: {"model": ErrorEnvelope, "description": "Malformed body"}},
    )
    if ceremonies is None or completion is None:
        return

    async def options(
        payload: NativeRecoveryPasskeyOptionsBody, request: Request, response: Response
    ) -> Any:
        try:
            started = await ceremonies.begin_for_recovery(
                recovery_token=payload.recovery_token, origin=webauthn_ceremony_origin(request)
            )
        except PasskeyEnrollmentProofInvalid:
            return native_recovery_error_response()
        _no_store(response)
        return NativeRecoveryPasskeyOptionsView(
            public_key=public_key_to_json(dict(started.public_key)),
            enrollment_handle=started.enrollment_handle,
            expires_at=started.expires_at,
        )

    async def recover(
        payload: NativeRecoveryPasskeyBody, request: Request, response: Response
    ) -> Any:
        try:
            recovery_id, token_digest = parse_recovery_proof(payload.recovery_token)
        except PasskeyEnrollmentProofInvalid:
            return native_recovery_error_response()
        try:
            friendly_name = (
                normalize_friendly_name(payload.friendly_name)
                if payload.friendly_name is not None
                else passkey_label_from_user_agent(request.headers.get("user-agent"))
            )
        except PasskeyNameInvalid:
            return _error(422, "passkey_name_invalid", "the passkey name is invalid")
        try:
            verified = await ceremonies.verify(
                purpose=PasskeyEnrollmentPurpose.RECOVERY,
                binding_digest=token_digest,
                enrollment_handle=payload.enrollment_handle,
                credential=payload.credential,
                friendly_name=friendly_name,
            )
            recovered = await completion.recover(recovery_id=recovery_id, verified=verified)
        except PasskeyEnrollmentInvalid:
            return _error(
                422,
                "passkey_enrollment_invalid",
                "the passkey step is invalid, expired or already used; request new options",
            )
        except PasskeyEnrollmentProofInvalid:
            return native_recovery_error_response()
        _no_store(response)
        return NativeRecoveryPasskeyView(
            access_token=verified.session.raw_token,
            expires_at=verified.session_expires_at,
            credential_id=verified.credential_row_id,
            native_identity_id=recovered.native_identity_id,
            login_handle=recovered.login_handle,
            recovered_at=recovered.recovered_at,
            recovery_fact_id=recovered.recovery_fact_id,
            restricted_until=recovered.recovered_at + recovery_cooldown,
        )

    router.add_api_route(
        "/recovery:passkey-options",
        options,
        methods=["POST"],
        operation_id="nativeRecoveryPasskeyOptions",
        response_model=NativeRecoveryPasskeyOptionsView,
        status_code=status.HTTP_200_OK,
        summary="Begin registering a new passkey with an emailed recovery proof",
        description=(
            "The recovery proof is not a session and admits only this ceremony (or "
            "nativePasswordRecover). Returns WebAuthn creation options (user verification "
            "required, discoverable credential, relying party of X-RE-WebAuthn-Origin or "
            "Origin) and a single-use enrollment handle valid for five minutes. The proof is "
            "NOT consumed here, so opening the emailed link (or a mail scanner fetching it) "
            "changes nothing. Unknown, expired, used and revoked proofs are the same 401."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Recovery proof unavailable or invalid"},
            403: {"model": ErrorEnvelope, "description": "webauthn_origin_not_allowed"},
            422: {"model": ErrorEnvelope, "description": "Invalid input"},
        },
    )
    router.add_api_route(
        "/recovery:passkey",
        recover,
        methods=["POST"],
        operation_id="nativeRecoveryPasskeyRegister",
        response_model=NativeRecoveryPasskeyView,
        status_code=status.HTTP_201_CREATED,
        summary="Recover the account by registering a new passkey",
        description=(
            "One transaction: consumes the recovery proof (single use), registers the "
            "passkey, ends every existing session, records the immutable «account "
            "recovered» fact, places the identity in recovery_restricted and opens a "
            "session signed in with the new passkey. Existing passkeys and the password are "
            "kept. The response carries login_handle and recovery_fact_id so the caller can "
            "notify the owner through another channel. While restricted, authority-changing "
            "operations answer 403 recovery_completion_required; recovery cannot be "
            "completed before restricted_until (403 recovery_cooldown_active). A rejected "
            "passkey (422 passkey_enrollment_invalid) leaves the proof usable."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Recovery proof unavailable or invalid"},
            422: {"model": ErrorEnvelope, "description": "Invalid passkey step or input"},
        },
    )
