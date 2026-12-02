from typing import Any

from sqlalchemy import text

from request_engine.platform.db.session import SessionFactory, set_tenant_context
from request_engine.platform.security.delegation import (
    DelegationSnapshot,
    DelegationStatus,
)


class PostgresDelegationReader:
    """Tenant-scoped delegation and delegator-authority reads under RLS."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def read_delegation(
        self, *, organization_id: Any, delegation_id: Any
    ) -> DelegationSnapshot | None:
        async with self._session_factory() as session, session.begin():
            await set_tenant_context(session, organization_id)
            row = (
                await session.execute(
                    text(
                        """
                        SELECT d.id, d.organization_id, d.delegator_principal_id,
                               d.delegate_principal_id, d.allowed_capabilities,
                               d.status, d.not_before, d.expires_at,
                               COALESCE(
                                   delegator.active
                                   AND delegator.principal_kind = 'human'
                                   AND delegator.principal_plane = 'tenant',
                                   false
                               ) AS delegator_is_active_human
                          FROM request_engine.delegations d
                          LEFT JOIN request_engine.principals delegator
                            ON delegator.organization_id = d.organization_id
                           AND delegator.id = d.delegator_principal_id
                         WHERE d.id = :delegation_id
                        """
                    ),
                    {"delegation_id": delegation_id},
                )
            ).fetchone()
        if row is None:
            return None
        return DelegationSnapshot(
            delegation_id=row[0],
            organization_id=row[1],
            delegator_principal_id=row[2],
            delegate_principal_id=row[3],
            allowed_capabilities=frozenset(row[4]),
            status=DelegationStatus(row[5]),
            not_before=row[6],
            expires_at=row[7],
            delegator_is_active_human=bool(row[8]),
        )

    async def read_delegator_operational_capabilities(
        self, *, organization_id: Any, principal_id: Any
    ) -> frozenset[str]:
        async with self._session_factory() as session, session.begin():
            await set_tenant_context(session, organization_id)
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT g.capability_key
                          FROM request_engine.principal_authority_grants g
                          JOIN request_engine.principals p
                            ON p.organization_id = g.organization_id
                           AND p.id = g.principal_id
                         WHERE g.organization_id = :organization_id
                           AND g.principal_id = :principal_id
                           AND g.principal_plane = 'tenant'
                           AND g.authority_plane = 'operational'
                           AND g.status = 'active'
                           AND p.active
                           AND p.principal_kind = 'human'
                        """
                    ),
                    {
                        "organization_id": organization_id,
                        "principal_id": principal_id,
                    },
                )
            ).fetchall()
        return frozenset(row[0] for row in rows)
