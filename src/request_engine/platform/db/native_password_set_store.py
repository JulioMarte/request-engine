"""PostgreSQL boundary for adding the first password from a passkey session (ADR 0028)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text

from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_password_set import NativePasswordSetOutcome


class PostgresNativePasswordSetStore:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def set_password_from_session(
        self, *, session_id: UUID, credential_id: UUID, verifier: str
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
        return NativePasswordSetOutcome(str(value))


__all__ = ["PostgresNativePasswordSetStore"]
