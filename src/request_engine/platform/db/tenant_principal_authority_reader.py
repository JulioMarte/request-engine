from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.platform.db.session import SessionFactory, set_tenant_context
from request_engine.platform.security.capabilities import capability_definition
from request_engine.platform.security.capability_types import AuthorityPlane
from request_engine.platform.security.execution_context import current_actor_context
from request_engine.platform.security.principal_authority import (
    CapabilityRequired,
    PrincipalAuthorityMaterializationError,
    PrincipalAuthorityReader,
    PrincipalAuthoritySnapshot,
)


async def require_current_tenant_capability(
    session: AsyncSession, *, organization_id: UUID, principal_id: UUID, capability: str
) -> None:
    """Serialize a current standing-grant check on the Principal before owner effects.

    Grant mutation bumps this Principal's revision. Do not lock grant rows after
    this root: a grant-update trigger may already hold that row and wait for it.
    A second statement observes committed grants after any winning root updater.
    """
    definition = capability_definition(capability)
    actor = current_actor_context()
    if (
        definition is None
        or definition.authority_plane is AuthorityPlane.PLATFORM
        or (
            actor is not None
            and (actor.organization_id != organization_id or actor.principal_id != principal_id)
        )
    ):
        raise CapabilityRequired(capability)
    if actor is not None and actor.delegated:
        await _require_current_delegated_capability(
            session,
            organization_id=organization_id,
            agent_principal_id=principal_id,
            actor_delegation_id=actor.delegation_id,
            delegator_principal_id=actor.authority_principal_id,
            keys=[capability, *definition.legacy_aliases],
            capability=capability,
        )
        return
    principal = await session.execute(
        text("""
            SELECT id FROM request_engine.principals
            WHERE organization_id=:org AND id=:principal
              AND principal_plane='tenant' AND active FOR SHARE
        """),
        {"org": organization_id, "principal": principal_id},
    )
    if principal.scalar_one_or_none() is None:
        raise CapabilityRequired(capability)
    granted = await session.execute(
        text("""
            SELECT EXISTS(SELECT 1 FROM request_engine.principal_authority_grants
                WHERE organization_id=:org AND principal_id=:principal
                  AND principal_plane='tenant' AND authority_plane='operational'
                  AND status='active' AND capability_key=ANY(CAST(:keys AS text[])))
        """),
        {
            "org": organization_id,
            "principal": principal_id,
            "keys": [capability, *definition.legacy_aliases],
        },
    )
    if not granted.scalar_one():
        raise CapabilityRequired(capability)


async def _require_current_delegated_capability(
    session: AsyncSession,
    *,
    organization_id: UUID,
    agent_principal_id: UUID,
    actor_delegation_id: UUID | None,
    delegator_principal_id: UUID,
    keys: list[str],
    capability: str,
) -> None:
    """Delegated mode: the HUMAN delegator's current grant, inside the delegation.

    The serialization root is the delegator Principal (grant mutation bumps it), then
    the AGENT must still be active and the delegation still active, in its window,
    naming this AGENT and allowing the capability. Never the AGENT's standing grants.
    """
    delegator = await session.execute(
        text("""
            SELECT id FROM request_engine.principals
            WHERE organization_id=:org AND id=:principal AND principal_kind='human'
              AND principal_plane='tenant' AND active FOR SHARE
        """),
        {"org": organization_id, "principal": delegator_principal_id},
    )
    if delegator.scalar_one_or_none() is None:
        raise CapabilityRequired(capability)
    current = await session.execute(
        text("""
            SELECT EXISTS(
                SELECT 1 FROM request_engine.delegations d
                  JOIN request_engine.principals agent
                    ON agent.organization_id=d.organization_id
                   AND agent.id=d.delegate_principal_id AND agent.active
                 WHERE d.organization_id=:org AND d.id=:delegation
                   AND d.delegate_principal_id=:agent
                   AND d.delegator_principal_id=:principal
                   AND d.status='active'
                   AND d.not_before<=clock_timestamp() AND clock_timestamp()<d.expires_at
                   AND d.allowed_capabilities && CAST(:keys AS text[]))
            AND EXISTS(SELECT 1 FROM request_engine.principal_authority_grants
                WHERE organization_id=:org AND principal_id=:principal
                  AND principal_plane='tenant' AND authority_plane='operational'
                  AND status='active' AND capability_key=ANY(CAST(:keys AS text[])))
        """),
        {
            "org": organization_id,
            "delegation": actor_delegation_id,
            "agent": agent_principal_id,
            "principal": delegator_principal_id,
            "keys": keys,
        },
    )
    if not current.scalar_one():
        raise CapabilityRequired(capability)


def materialize_tenant_authority(
    *, principal_id: UUID, rows: Sequence[Mapping[str, Any]]
) -> PrincipalAuthoritySnapshot | None:
    if not rows:
        return None
    principal = rows[0]
    if not principal["active"]:
        return None

    capabilities: set[str] = set()
    delegable: set[str] = set()
    for row in rows:
        key = row["capability_key"]
        if key is None:
            continue
        definition = capability_definition(str(key))
        if definition is None:
            raise PrincipalAuthorityMaterializationError(f"unknown persisted capability: {key}")
        if definition.authority_plane is AuthorityPlane.PLATFORM:
            raise PrincipalAuthorityMaterializationError(
                f"platform capability returned by tenant authority boundary: {key}"
            )
        capabilities.add(str(key))
        if row["delegable"]:
            delegable.add(str(key))

    return PrincipalAuthoritySnapshot(
        principal_id=principal_id,
        principal_kind=str(principal["principal_kind"]),
        authority_revision=int(principal["authority_revision"]),
        capabilities=frozenset(capabilities),
        delegable_capabilities=frozenset(delegable),
    )


class PostgresTenantPrincipalAuthorityReader(PrincipalAuthorityReader):
    """Read current tenant authority under the tenant RLS boundary."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def read_tenant_principal_authority(
        self, *, organization_id: UUID, principal_id: UUID
    ) -> PrincipalAuthoritySnapshot | None:
        async with self._session_factory() as session, session.begin():
            await set_tenant_context(session, organization_id)
            rows = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT p.principal_kind,
                                   p.active,
                                   p.authority_revision,
                                   g.capability_key,
                                   g.delegable
                              FROM request_engine.principals AS p
                              LEFT JOIN request_engine.principal_authority_grants AS g
                                ON g.principal_id = p.id
                               AND g.organization_id = p.organization_id
                               AND g.principal_plane = 'tenant'
                               AND g.status = 'active'
                             WHERE p.id = :principal_id
                               AND p.organization_id = :organization_id
                               AND p.principal_plane = 'tenant'
                            """
                        ),
                        {
                            "principal_id": principal_id,
                            "organization_id": organization_id,
                        },
                    )
                )
                .mappings()
                .all()
            )

        normalized_rows: list[dict[str, Any]] = [
            {
                "principal_kind": row["principal_kind"],
                "active": row["active"],
                "authority_revision": row["authority_revision"],
                "capability_key": row["capability_key"],
                "delegable": row["delegable"],
            }
            for row in rows
        ]
        return materialize_tenant_authority(
            principal_id=principal_id,
            rows=normalized_rows,
        )
