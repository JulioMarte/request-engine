"""Passwordless sign-in on a new device with a one-time code sent to WhatsApp (ADR 0027).

    start   neutral request; when the handle is an active phone-number identity, PostgreSQL
            opens a challenge and queues its WhatsApp delivery
    redeem  the six digits the person typed -> a session that proves only control of the
            phone number (assurance ``out_of_band``)

The code is minted by the delivery worker immediately before it is sent and is never
persisted: PostgreSQL keeps only ``HMAC-SHA256(key, handle, code)`` with a deployment key it
never sees, so a database reader cannot brute-force the six digits offline. The same key
must be configured in the API, the control plane and the worker.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID, uuid4

from request_engine.platform.security.native_auth import (
    CredentialInvalid,
    OpaqueTokenMaterial,
    issue_opaque_token,
    normalize_login_handle,
)

SIGN_IN_CODE_LENGTH = 6
SIGN_IN_CODE_LIFETIME = timedelta(minutes=5)
SIGN_IN_CODE_MAX_ATTEMPTS = 5
_MIN_KEY_BYTES = 32
_PHONE_HANDLE = re.compile(r"[0-9]{8,15}")
_CODE = re.compile(r"[0-9]{6}")
_DIGEST_CONTEXT = "request-engine.native-sign-in-code.v1"
_DEFAULT_SESSION_TTL = timedelta(hours=12)


class SignInCodeUnavailable(RuntimeError):
    """The deployment has no sign-in code key; the feature is off."""


@dataclass(frozen=True, slots=True)
class SignInCodeKey:
    """Deployment secret shared by the API, the control plane and the worker."""

    material: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if len(self.material) < _MIN_KEY_BYTES:
            raise ValueError("the sign-in code key must contain at least 32 bytes")

    def digest(self, *, login_handle: str, code: str) -> bytes:
        message = f"{_DIGEST_CONTEXT}\n{login_handle}\n{code}".encode()
        return hmac.new(self.material, message, hashlib.sha256).digest()


def new_sign_in_code() -> str:
    """Six uniformly random digits from the operating system CSPRNG."""

    return f"{secrets.randbelow(10**SIGN_IN_CODE_LENGTH):0{SIGN_IN_CODE_LENGTH}d}"


def phone_login_handle(value: str) -> str | None:
    """The normalized handle when it is 8-15 digits (E.164 without «+»), else None."""

    try:
        handle = normalize_login_handle(value)
    except ValueError:
        return None
    return handle if _PHONE_HANDLE.fullmatch(handle) else None


@dataclass(frozen=True, slots=True)
class SignInCodeSession:
    native_identity_id: UUID
    session_id: UUID
    raw_token: str = field(repr=False)
    expires_at: datetime


class SignInCodeStore(Protocol):
    async def start(
        self,
        *,
        identity_authority_id: UUID,
        login_handle: str,
        challenge_id: UUID,
        delivery_id: UUID,
    ) -> bool: ...

    async def redeem(
        self,
        *,
        identity_authority_id: UUID,
        login_handle: str,
        code_digest: bytes,
        token: OpaqueTokenMaterial,
        session_expires_at: datetime,
    ) -> UUID | None: ...


class NativeSignInCodeService:
    def __init__(
        self,
        *,
        store: SignInCodeStore,
        key: SignInCodeKey | None,
        clock: Callable[[], datetime] | None = None,
        session_ttl: timedelta = _DEFAULT_SESSION_TTL,
    ) -> None:
        if session_ttl <= timedelta(0):
            raise ValueError("session_ttl must be positive")
        self._store = store
        self._key = key
        self._clock = clock or (lambda: datetime.now(UTC))
        self._session_ttl = session_ttl

    @property
    def available(self) -> bool:
        return self._key is not None

    async def start(self, *, identity_authority_id: UUID, login_handle: str) -> None:
        """Queue a code when possible; the caller answers the same way regardless."""

        if self._key is None:
            raise SignInCodeUnavailable("sign-in codes are not configured")
        handle = phone_login_handle(login_handle)
        if handle is None:
            return
        await self._store.start(
            identity_authority_id=identity_authority_id,
            login_handle=handle,
            challenge_id=uuid4(),
            delivery_id=uuid4(),
        )

    async def redeem(
        self, *, identity_authority_id: UUID, login_handle: str, code: str
    ) -> SignInCodeSession:
        if self._key is None:
            raise SignInCodeUnavailable("sign-in codes are not configured")
        handle = phone_login_handle(login_handle)
        typed = "".join(code.split())
        if handle is None or not _CODE.fullmatch(typed):
            raise CredentialInvalid("sign-in code is invalid")
        token = issue_opaque_token()
        expires_at = self._clock() + self._session_ttl
        identity_id = await self._store.redeem(
            identity_authority_id=identity_authority_id,
            login_handle=handle,
            code_digest=self._key.digest(login_handle=handle, code=typed),
            token=token,
            session_expires_at=expires_at,
        )
        if identity_id is None:
            raise CredentialInvalid("sign-in code is invalid")
        return SignInCodeSession(
            native_identity_id=identity_id,
            session_id=token.token_id,
            raw_token=token.raw_token,
            expires_at=expires_at,
        )
