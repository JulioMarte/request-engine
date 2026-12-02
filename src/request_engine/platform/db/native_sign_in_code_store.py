"""PostgreSQL boundary of WhatsApp sign-in codes (ADR 0027, migration 0050)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import text

from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_auth import OpaqueTokenMaterial


class PostgresSignInCodeStore:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def start(
        self,
        *,
        identity_authority_id: UUID,
        login_handle: str,
        challenge_id: UUID,
        delivery_id: UUID,
    ) -> bool:
        async with self._session_factory() as session, session.begin():
            value = await session.scalar(
                text(
                    "SELECT request_auth.start_native_sign_in_code("
                    ":authority, :handle, :challenge_id, :delivery_id)"
                ),
                {
                    "authority": identity_authority_id,
                    "handle": login_handle,
                    "challenge_id": challenge_id,
                    "delivery_id": delivery_id,
                },
            )
        return value is True

    async def redeem(
        self,
        *,
        identity_authority_id: UUID,
        login_handle: str,
        code_digest: bytes,
        token: OpaqueTokenMaterial,
        session_expires_at: datetime,
    ) -> UUID | None:
        # One transaction that always commits: a wrong code must stay counted.
        async with self._session_factory() as session, session.begin():
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT outcome, native_identity_id"
                            " FROM request_auth.redeem_native_sign_in_code("
                            ":authority, :handle, :code_digest, :session_id, :token_digest,"
                            " :fingerprint, :expires_at)"
                        ),
                        {
                            "authority": identity_authority_id,
                            "handle": login_handle,
                            "code_digest": code_digest,
                            "session_id": token.token_id,
                            "token_digest": token.digest,
                            "fingerprint": token.fingerprint,
                            "expires_at": session_expires_at,
                        },
                    )
                )
                .mappings()
                .one()
            )
        if row["outcome"] != "session" or row["native_identity_id"] is None:
            return None
        return UUID(str(row["native_identity_id"]))
