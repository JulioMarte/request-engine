"""Sign in on a new device with a one-time code sent to WhatsApp (ADR 0027).

    sign-in-code:start      neutral request; a worker sends six digits to +<login_handle>
    sessions:sign-in-code   the typed code -> a session that proves the phone number only

The resulting session works for ordinary tasks and can register a passkey, but it is never a
recent proof: staff/platform authority, passkey removal, recovery settings and every other
operation that asks for a recent confirmation require a passkey (step-up or action proof).
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.native_sign_in_code import (
    NativeSignInCodeService,
    SignInCodeUnavailable,
)


class NativeSignInCodeStartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login_handle: str = Field(
        min_length=1,
        max_length=320,
        description="The account's login handle: the WhatsApp number in E.164 digits "
        "without «+» (e.g. 18095550123).",
    )


class NativeSignInCodeSessionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login_handle: str = Field(min_length=1, max_length=320)
    code: str = Field(min_length=1, max_length=32, repr=False, description="The six digits.")


class NativeSignInCodeSessionView(BaseModel):
    access_token: str = Field(repr=False)
    token_type: str = "Bearer"
    expires_at: datetime
    authentication_methods: list[Literal["sign_in_code"]] = Field(
        default_factory=lambda: ["sign_in_code"]
    )
    authentication_assurance: Literal["out_of_band"] = "out_of_band"
    user_verified: Literal[False] = False
    native_identity_id: UUID


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _unavailable() -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "error": {
                "code": "native_sign_in_code_unavailable",
                "message": "sign-in codes are not configured on this deployment",
                "retryable": False,
                "resolution": "contact_operator",
            }
        },
        headers={"Cache-Control": "no-store"},
    )


def register_sign_in_code_routes(
    router: APIRouter,
    *,
    identity_authority_id: UUID,
    service: NativeSignInCodeService | None,
) -> None:
    async def start(payload: NativeSignInCodeStartBody) -> Response:
        if service is None or not service.available:
            return _unavailable()
        try:
            await service.start(
                identity_authority_id=identity_authority_id, login_handle=payload.login_handle
            )
        except SignInCodeUnavailable:
            return _unavailable()
        # Identical for unknown accounts, non-phone handles, Platform Owners, limited
        # requests and unavailable delivery.
        response = Response(status_code=status.HTTP_202_ACCEPTED)
        _no_store(response)
        return response

    async def sign_in(
        payload: NativeSignInCodeSessionBody, response: Response
    ) -> NativeSignInCodeSessionView | JSONResponse:
        if service is None or not service.available:
            return _unavailable()
        try:
            issued = await service.redeem(
                identity_authority_id=identity_authority_id,
                login_handle=payload.login_handle,
                code=payload.code,
            )
        except SignInCodeUnavailable:
            return _unavailable()
        _no_store(response)
        return NativeSignInCodeSessionView(
            access_token=issued.raw_token,
            expires_at=issued.expires_at,
            native_identity_id=issued.native_identity_id,
        )

    router.add_api_route(
        "/sign-in-code:start",
        start,
        methods=["POST"],
        operation_id="nativeSignInCodeStart",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=None,
        summary="Ask for a one-time sign-in code by WhatsApp (always the same answer)",
        description=(
            "Always 202 with an empty body: it never reveals whether the account exists, "
            "whether its handle is a phone number or whether a message was sent. When the "
            "handle is an active account whose login handle is 8-15 digits, a six-digit code "
            "valid for 5 minutes (5 attempts, single use) is sent by WhatsApp to "
            "+<login_handle>; a new request replaces the previous code. At most one request "
            "per account every 30 seconds and six per hour (silently ignored beyond that), on "
            "top of the authentication rate limit (429 request_rate_exceeded). Platform "
            "Owners never receive codes. 503 native_sign_in_code_unavailable when the "
            "deployment has no sign-in code key."
        ),
        responses={
            422: {"model": ErrorEnvelope, "description": "Malformed body"},
            503: {"model": ErrorEnvelope, "description": "native_sign_in_code_unavailable"},
        },
    )
    router.add_api_route(
        "/sessions:sign-in-code",
        sign_in,
        methods=["POST"],
        operation_id="nativeSessionCreateWithSignInCode",
        response_model=NativeSignInCodeSessionView,
        status_code=status.HTTP_201_CREATED,
        summary="Sign in with the code received by WhatsApp",
        description=(
            "Consumes the open code and returns a session like nativeSessionCreate, with "
            "authentication_assurance out_of_band and user_verified false. A wrong, expired, "
            "used or unknown code, or an unknown account, is the same 401; the fifth wrong "
            "attempt ends the code. The session is never a recent proof: operations that ask "
            "for a recent confirmation answer 403 reauthentication_required until a passkey "
            "steps up the session. A passkey registered from this session waits "
            "(action_proofs_from) before it can approve actions."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Code or account invalid"},
            422: {"model": ErrorEnvelope, "description": "Malformed body"},
            503: {"model": ErrorEnvelope, "description": "native_sign_in_code_unavailable"},
        },
    )
