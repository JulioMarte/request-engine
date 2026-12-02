"""PostgreSQL boundary for the optional login email (ADR 0029).

``attach_login_email`` runs INSIDE the caller's transaction (identity enrollment, invitation
enrollment or first password from a passkey); any outcome but ``attached`` raises, so the
caller's ``session.begin()`` rolls the whole command back.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.platform.security.native_login_email import (
    LoginEmailSource,
    raise_for_attach_outcome,
)


async def attach_login_email(
    session: AsyncSession,
    *,
    native_identity_id: UUID,
    login_email: str,
    source: LoginEmailSource,
) -> None:
    value = await session.scalar(
        text(
            "SELECT request_auth.attach_native_login_email("
            "CAST(:identity AS uuid), CAST(:login_email AS text), CAST(:source AS text))"
        ),
        {"identity": native_identity_id, "login_email": login_email, "source": source.value},
    )
    raise_for_attach_outcome(value)


async def read_login_email(session: AsyncSession, *, native_identity_id: UUID) -> str | None:
    value = await session.scalar(
        text("SELECT request_auth.read_native_login_email(CAST(:identity AS uuid))"),
        {"identity": native_identity_id},
    )
    return None if value is None else str(value)


__all__ = ["attach_login_email", "read_login_email"]
