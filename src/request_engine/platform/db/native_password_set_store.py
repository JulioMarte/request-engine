"""PostgreSQL boundary for adding the first password from a passkey session (ADR 0028)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text

from request_engine.platform.db.native_login_email_store import attach_login_email
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_login_email import LoginEmailSource
from request_engine.platform.security.native_password_set import NativePasswordSetOutcome


class PostgresNativePasswordSetStore:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def set_password_from_session(
        self,
        *,
        session_id: UUID,
        credential_id: UUID,
        verifier: str,
        login_email: str | None = None,
        native_identity_id: UUID | None = None,
    ) -> NativePasswordSetOutcome:
        async with self._session_factory() as session, session.begin():
            value = await session.scalar(
                text(
                    "SELECT request_auth.set_native_password_from_session("
                    "CAST(:session_id AS uuid), CAST(:credential_id AS uuid), "
                    "CAST(:verifier AS text))"
                ),
                {"session_id": session_id, "credential_id": credential_id, "verifier": verifier},
            )
            outcome = NativePasswordSetOutcome(str(value))
            if outcome is NativePasswordSetOutcome.SET and login_email is not None:
                if native_identity_id is None:
                    raise ValueError("native_identity_id is required with login_email")
                # Same transaction (ADR 0029): a taken alias also undoes the password. The
                # definer accepts only an identity whose password_added fact is from this
                # transaction, so a mismatched identity is refused, never aliased.
                await attach_login_email(
                    session,
                    native_identity_id=native_identity_id,
                    login_email=login_email,
                    source=LoginEmailSource.PASSWORD_SET,
                )
        return outcome


__all__ = ["PostgresNativePasswordSetStore"]
