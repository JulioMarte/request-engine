"""Fenced worker for platform WhatsApp deliveries of native authentication (ADR 0027).

Purposes: ``auth.sign_in_code`` (a fresh six-digit code minted here, right before sending,
whose HMAC digest is stored first), ``auth.passkey_added`` and ``auth.password_added`` (ADR
0028; no secret: the password is never in the row or the message). The code lives
only in this process's memory and in the outgoing message: it is never written to the
database, the delivery row or a log. A retry mints a NEW code (the previous digest is
withdrawn), so an ambiguous attempt can never leave two valid codes.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol, cast
from uuid import UUID

from sqlalchemy import text

from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_sign_in_code import (
    SignInCodeKey,
    new_sign_in_code,
)
from request_engine.platform.worker.runtime import (
    LeaseLostWorkError,
    PermanentWorkError,
    RetryableWorkError,
)

SIGN_IN_CODE_PURPOSE = "auth.sign_in_code"
PASSKEY_ADDED_PURPOSE = "auth.passkey_added"
PASSWORD_ADDED_PURPOSE = "auth.password_added"
_OUTCOMES = frozenset({"accepted", "unknown", "failed"})


@dataclass(frozen=True, slots=True)
class AuthWhatsAppDeliveryLease:
    id: UUID
    purpose: str
    native_identity_id: UUID
    challenge_id: UUID | None
    destination: str = field(repr=False)
    render_values: Mapping[str, object]
    generation: int
    attempt_count: int
    deliver_before: datetime
    claim_token: UUID


class AuthWhatsAppSendStatus(StrEnum):
    ACCEPTED = "accepted"
    FAILED = "failed"
    RETRY = "retry"


@dataclass(frozen=True, slots=True)
class AuthWhatsAppMessage:
    """One platform (organization-less) WhatsApp message for the channels service."""

    delivery_id: UUID
    purpose: str
    destination: str = field(repr=False)
    values: Mapping[str, object] = field(repr=False)
    dedupe_key: str
    attempt_no: int
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class AuthWhatsAppSendResult:
    status: AuthWhatsAppSendStatus
    provider_message_id: str | None = None
    error_class: str | None = None


class AuthWhatsAppMessenger(Protocol):
    async def send(self, message: AuthWhatsAppMessage) -> AuthWhatsAppSendResult: ...


class PostgresAuthWhatsAppDeliveryLeaseStore:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def claim(
        self, *, limit: int = 20, lease: timedelta = timedelta(seconds=60)
    ) -> tuple[AuthWhatsAppDeliveryLease, ...]:
        if not 0 < limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        seconds = lease.total_seconds()
        if not 0 < seconds <= 900:
            raise ValueError("lease must be > 0 and <= 15 minutes")
        async with self._session_factory() as session, session.begin():
            rows = (
                (
                    await session.execute(
                        text(
                            "SELECT * FROM request_auth.claim_native_auth_whatsapp_deliveries("
                            "CAST(:limit AS integer), CAST(:lease AS integer))"
                        ),
                        {"limit": limit, "lease": math.ceil(seconds)},
                    )
                )
                .mappings()
                .all()
            )
        return tuple(
            AuthWhatsAppDeliveryLease(
                id=cast(UUID, row["delivery_id"]),
                purpose=str(row["purpose"]),
                native_identity_id=cast(UUID, row["native_identity_id"]),
                challenge_id=cast(UUID | None, row["challenge_id"]),
                destination=str(row["destination"]),
                render_values=dict(cast(Mapping[str, object], row["render_values"])),
                generation=int(row["generation"]),
                attempt_count=int(row["attempt_count"]),
                deliver_before=cast(datetime, row["deliver_before"]),
                claim_token=cast(UUID, row["claim_token"]),
            )
            for row in rows
        )

    async def activate(
        self, lease: AuthWhatsAppDeliveryLease, *, code_digest: bytes
    ) -> datetime | None:
        async with self._session_factory() as session, session.begin():
            return cast(
                datetime | None,
                await session.scalar(
                    text(
                        "SELECT request_auth.activate_native_sign_in_code("
                        ":id, :token, :generation, :digest)"
                    ),
                    {
                        "id": lease.id,
                        "token": lease.claim_token,
                        "generation": lease.generation,
                        "digest": code_digest,
                    },
                ),
            )

    async def complete(
        self,
        lease: AuthWhatsAppDeliveryLease,
        *,
        outcome: str | None = None,
        error_class: str | None = None,
        provider_message_id: str | None = None,
    ) -> bool:
        # The runtime's own completion call (no outcome) is a no-op: the processor already
        # recorded the provider outcome under the same fence.
        if outcome is None:
            return True
        if outcome not in _OUTCOMES:
            raise ValueError("outcome must be accepted, unknown or failed")
        async with self._session_factory() as session, session.begin():
            return (
                await session.scalar(
                    text(
                        "SELECT request_auth.complete_native_auth_whatsapp_delivery("
                        ":id, :token, :outcome, :error_class, :message_id)"
                    ),
                    {
                        "id": lease.id,
                        "token": lease.claim_token,
                        "outcome": outcome,
                        "error_class": error_class,
                        "message_id": provider_message_id,
                    },
                )
            ) is True

    async def retry_after(
        self, lease: AuthWhatsAppDeliveryLease, *, delay: timedelta, error_class: str
    ) -> str:
        seconds = delay.total_seconds()
        if not 0 <= seconds <= 86400:
            raise ValueError("retry delay must be between 0 and 24 hours")
        async with self._session_factory() as session, session.begin():
            return str(
                await session.scalar(
                    text(
                        "SELECT request_auth.retry_native_auth_whatsapp_delivery("
                        ":id, :token, CAST(:delay AS integer), :error_class)"
                    ),
                    {
                        "id": lease.id,
                        "token": lease.claim_token,
                        "delay": math.ceil(seconds),
                        "error_class": error_class,
                    },
                )
            )

    async def dead_letter(self, lease: AuthWhatsAppDeliveryLease, *, error_class: str) -> bool:
        return await self.complete(lease, outcome="failed", error_class=error_class)

    async def renew(self, lease: AuthWhatsAppDeliveryLease, *, extension: timedelta) -> bool:
        seconds = extension.total_seconds()
        if not 0 < seconds <= 900:
            raise ValueError("lease extension must be > 0 and <= 15 minutes")
        async with self._session_factory() as session, session.begin():
            return (
                await session.scalar(
                    text(
                        "SELECT request_auth.renew_native_auth_whatsapp_delivery_lease("
                        ":id, :token, CAST(:seconds AS integer))"
                    ),
                    {"id": lease.id, "token": lease.claim_token, "seconds": math.ceil(seconds)},
                )
            ) is True


class AuthWhatsAppDeliveryProcessor:
    def __init__(
        self,
        store: PostgresAuthWhatsAppDeliveryLeaseStore,
        messenger: AuthWhatsAppMessenger,
        *,
        key: SignInCodeKey,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._messenger = messenger
        self._key = key
        self._clock = clock or (lambda: datetime.now(UTC))

    async def process(self, lease: AuthWhatsAppDeliveryLease) -> None:
        if lease.purpose == SIGN_IN_CODE_PURPOSE:
            values, expires_at = await self._fresh_code(lease)
        elif lease.purpose in (PASSKEY_ADDED_PURPOSE, PASSWORD_ADDED_PURPOSE):
            values, expires_at = dict(lease.render_values), lease.deliver_before
        else:
            raise PermanentWorkError("unknown_auth_whatsapp_purpose")
        message = AuthWhatsAppMessage(
            delivery_id=lease.id,
            purpose=lease.purpose,
            destination=lease.destination,
            values=values,
            dedupe_key=f"{lease.purpose}:{lease.id}:{lease.generation}",
            attempt_no=lease.attempt_count,
            expires_at=expires_at,
        )
        try:
            result = await self._messenger.send(message)
        except Exception as exc:
            raise RetryableWorkError(f"transport_{type(exc).__name__}") from exc
        if result.status is AuthWhatsAppSendStatus.RETRY:
            raise RetryableWorkError(result.error_class or "provider_retryable")
        outcome = "accepted" if result.status is AuthWhatsAppSendStatus.ACCEPTED else "failed"
        completed = await self._store.complete(
            lease,
            outcome=outcome,
            error_class=None
            if outcome == "accepted"
            else (result.error_class or "provider_failed"),
            provider_message_id=result.provider_message_id,
        )
        if not completed:
            raise LeaseLostWorkError("auth_whatsapp_completion_fence_lost")

    async def _fresh_code(
        self, lease: AuthWhatsAppDeliveryLease
    ) -> tuple[dict[str, object], datetime]:
        handle = lease.destination.removeprefix("+")
        code = new_sign_in_code()
        expires_at = await self._store.activate(
            lease, code_digest=self._key.digest(login_handle=handle, code=code)
        )
        if expires_at is None:
            # A newer request, a consumed or expired challenge, or a lost fence: never send.
            raise PermanentWorkError("sign_in_code_challenge_closed")
        remaining = (expires_at - self._clock()).total_seconds()
        values: dict[str, object] = {
            **lease.render_values,
            "code": code,
            "expires_minutes": max(1, math.ceil(remaining / 60)),
        }
        return values, expires_at
