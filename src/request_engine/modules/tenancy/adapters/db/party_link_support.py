"""Transaction plumbing shared by the F1 third-party authority commands.

One Session and one tenant transaction per command: idempotency acquire/replay,
Party locks taken `FOR SHARE` in id order (Party deactivation takes `FOR UPDATE`
on the same row, so a deactivation serializes with an in-flight grant), the
command's own writes, an audit append and the idempotency completion.
"""

from collections.abc import Awaitable, Callable
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.tenancy.application.errors import PartyNotFound
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import acquire_idempotency

_LOCK_PARTIES_SQL = text(
    "SELECT id, active FROM request_engine.parties"
    " WHERE organization_id = :organization_id AND id = ANY(:party_ids)"
    " ORDER BY id FOR SHARE"
)


async def lock_parties(
    session: AsyncSession,
    organization_id: UUID,
    party_ids: tuple[UUID, ...],
    *,
    require_active: bool = True,
) -> None:
    """Share-lock the Parties in id order; any missing (or inactive) one is opaque 404."""

    rows = (
        await session.execute(
            _LOCK_PARTIES_SQL,
            {"organization_id": organization_id, "party_ids": list(set(party_ids))},
        )
    ).mappings()
    usable = {
        cast(UUID, row["id"]) for row in rows if not require_active or cast(bool, row["active"])
    }
    for party_id in party_ids:
        if party_id not in usable:
            raise PartyNotFound(party_id)


async def audit_link(
    session: AsyncSession,
    *,
    organization_id: UUID,
    principal_id: UUID,
    capability: str,
    aggregate_kind: str,
    aggregate_id: UUID,
    idempotency_id: UUID,
    details: dict[str, object],
) -> None:
    await append_audit(
        session,
        organization_id=organization_id,
        principal_id=principal_id,
        command_name=capability,
        aggregate_kind=aggregate_kind,
        aggregate_id=aggregate_id,
        idempotency_id=idempotency_id,
        details=details,
    )


async def run_authority_command[V](
    session_factory: SessionFactory,
    *,
    organization_id: UUID,
    principal_id: UUID,
    capability: str,
    idempotency_key: str,
    fingerprint: str,
    replay: Callable[[dict[str, object]], V],
    mutate: Callable[[AsyncSession, UUID], Awaitable[V]],
) -> V:
    """Run one idempotent third-party authority command in one tenant transaction."""

    async with tenant_transaction(session_factory, organization_id) as session:
        idempotency_id, replay_data = await acquire_idempotency(
            session,
            organization_id=organization_id,
            principal_id=principal_id,
            capability=capability,
            idempotency_key=idempotency_key,
            fingerprint=fingerprint,
        )
        if replay_data is not None:
            return replay(replay_data)
        return await mutate(session, idempotency_id)
