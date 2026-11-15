"""Add an optional password to a passkey-only account (ADR 0028).

    password:set   bearer = a session whose last proof is a recent user-verified passkey

The product stays passkey-first with the WhatsApp code (ADR 0027); a password is an extra,
optional way in. A WhatsApp-code session, a password session, a recovery session or a session
of an account inside an unfinished recovery is refused, and an account that already has a
password must use ``PUT /auth/native/password`` (rotation).
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from request_engine.entrypoints.http.errors import render_error_response
from request_engine.entrypoints.http.native_auth_errors import (
    login_email_error_response,
    native_identity_input_error_response,
)
from request_engine.platform.http.errors import ErrorBody, ErrorEnvelope, ErrorResolution
from request_engine.platform.security.assurance import AuthenticationAssurance
from request_engine.platform.security.authentication import AuthenticatedSubject
from request_engine.platform.security.freshness import require_phishing_resistant_authentication
from request_engine.platform.security.native_auth import (
    PasswordPolicyViolation,
    parse_opaque_token,
)
from request_engine.platform.security.native_http import bearer_token
from request_engine.platform.security.native_login_email import (
    LoginEmailInvalid,
    LoginEmailNotAllowed,
    LoginEmailUnavailable,
    normalize_login_email,
)
from request_engine.platform.security.native_password_set import (
    NativePasswordSetService,
    PasswordAlreadySet,
)
from request_engine.platform.security.native_session import (
    NativeSessionAuthenticator,
    NativeSessionEvidence,
)


class NativePasswordSetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    new_password: str = Field(
        min_length=1,
        max_length=1024,
        repr=False,
        description="At least 12 characters and at most 1024 UTF-8 bytes.",
    )
    login_email: str | None = Field(
        default=None,
        max_length=1024,
        description=(
            "Optional login email set in the same transaction as the password (ADR 0029): "
            "afterwards POST /auth/native/sessions accepts it in place of the login handle. "
            "Never verified, never a recovery factor."
        ),
    )


class NativePasswordSetView(BaseModel):
    credential_id: UUID
    login_email: str | None = None


@dataclass(frozen=True, slots=True)
class _SessionFreshness:
    authentication_assurance: AuthenticationAssurance | None
    user_verified: bool
    recovery_derived: bool
    recovery_restricted: bool
    authenticated_at: datetime | None


def require_recent_passkey_subject(subject: AuthenticatedSubject) -> None:
    """A recent (five minutes) user-verified passkey proof that may count as recent at all."""

    metadata = subject.metadata
    try:
        assurance: AuthenticationAssurance | None = AuthenticationAssurance(
            metadata.get("authentication_assurance")
        )
    except ValueError:
        assurance = None
    authenticated_at: datetime | None = None
    if metadata.get("freshness_eligible") != "false":
        try:
            authenticated_at = datetime.fromisoformat(metadata.get("authenticated_at", ""))
        except ValueError:
            authenticated_at = None
    require_phishing_resistant_authentication(
        _SessionFreshness(
            authentication_assurance=assurance,
            user_verified=metadata.get("user_verified") == "true",
            recovery_derived=metadata.get("recovery_derived") == "true",
            recovery_restricted=metadata.get("recovery_restricted") == "true",
            authenticated_at=authenticated_at,
        ),
        now=datetime.now(UTC),
    )


def _password_already_set() -> JSONResponse:
    return render_error_response(
        status.HTTP_409_CONFLICT,
        ErrorBody(
            code="password_already_set",
            message="the account already has a password; change it with PUT /auth/native/password",
            resolution=ErrorResolution.FIX_REQUEST,
            retryable=False,
        ),
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def register_password_set_routes(
    router: APIRouter,
    *,
    authenticator: NativeSessionAuthenticator,
    service: NativePasswordSetService,
) -> Callable[..., Coroutine[Any, Any, Any]]:
    """Mount ``POST /password:set``; returns the endpoint so the caller marks it session-bound."""

    async def set_password(
        payload: NativePasswordSetBody, request: Request, response: Response
    ) -> NativePasswordSetView | JSONResponse:
        raw_token = bearer_token(request)
        parsed = parse_opaque_token(raw_token)
        subject = await authenticator.authenticate(NativeSessionEvidence(raw_token))
        require_recent_passkey_subject(subject)
        try:
            login_email = (
                None if payload.login_email is None else normalize_login_email(payload.login_email)
            )
            credential_id = await service.set_password(
                session_id=parsed.token_id,
                new_password=payload.new_password,
                login_email=login_email,
                native_identity_id=UUID(subject.subject_id),
            )
        except PasswordPolicyViolation as exc:
            return native_identity_input_error_response(exc)
        except PasswordAlreadySet:
            return _password_already_set()
        except (LoginEmailInvalid, LoginEmailUnavailable, LoginEmailNotAllowed) as exc:
            return login_email_error_response(exc)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return NativePasswordSetView(credential_id=credential_id, login_email=login_email)

    router.add_api_route(
        "/password:set",
        set_password,
        methods=["POST"],
        operation_id="nativePasswordSetCurrent",
        response_model=NativePasswordSetView,
        status_code=status.HTTP_201_CREATED,
        summary="Add a password to the current account (optional; needs a recent passkey)",
        description=(
            "Creates the first password of the bearer session's account, for accounts created "
            "with a passkey only. The session's last proof must be a user-verified passkey of "
            "at most 5 minutes that may count as recent (sign in or step up with a passkey "
            "first): a WhatsApp-code session, a password session, a recovery session or a "
            "passkey still in its waiting period answers 403. The identity is taken only from "
            "the bearer. Other sessions stay signed in. When the login handle is a phone "
            "number, auth.password_added is queued to that WhatsApp. Afterwards "
            "recovery-readiness reports has_password true and POST /auth/native/sessions "
            "accepts the login handle with this password. Not an idempotency-key operation: "
            "after an ambiguous answer, read recovery-readiness (has_password) before "
            "retrying; a repeat answers 409 password_already_set. Optional login_email "
            "(ADR 0029) is validated before any write and set in the same transaction: "
            "422 login_email_invalid, 409 login_email_unavailable or 403 "
            "login_email_not_allowed (platform owner accounts) leave no password either."
        ),
        responses={
            401: {"model": ErrorEnvelope, "description": "Session invalid or unusable"},
            403: {
                "model": ErrorEnvelope,
                "description": (
                    "phishing_resistant_auth_required (code, password or recovery session), "
                    "recent_authentication_required (passkey older than 5 minutes or still "
                    "waiting), recovery_completion_required (unfinished account recovery), "
                    "login_email_not_allowed (platform owner account)"
                ),
            },
            409: {
                "model": ErrorEnvelope,
                "description": "password_already_set or login_email_unavailable",
            },
            422: {
                "model": ErrorEnvelope,
                "description": (
                    "validation_failed, password_policy_violation or login_email_invalid"
                ),
            },
        },
    )
    return set_password
