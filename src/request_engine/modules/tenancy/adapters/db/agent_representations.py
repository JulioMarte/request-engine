"""Agent operational Representation delegation over the RE-owned definer backstop.

READ/PLAN: Python validates the closed agent scope vocabulary, provenance and key.
LOCK/VALIDATE: idempotency is acquired first, then
``request_cmd.lock_agent_representation_manager`` re-asserts the current HUMAN
``agent.manage_authority`` manager before any receipt replay.
``request_engine.replace_agent_representations`` locks the agent profile/Principal
(exact authority revision), authority Party and the actor's delegable ceiling, then
WRITE revokes/inserts only non-delegable rows. EMIT is one append-only audit row in
the same transaction.
"""

from typing import NoReturn, Protocol, cast, runtime_checkable
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.tenancy.application.commands.agent_representations import (
    AgentRepresentationsState,
    ReplaceAgentRepresentationsCommand,
    ReplaceAgentRepresentationsResult,
    validate_agent_representation_scopes,
)
from request_engine.modules.tenancy.application.commands.staff_representations import (
    StaffRepresentation,
)
from request_engine.modules.tenancy.application.errors import (
    AgentGovernanceConflict,
    AgentGovernanceForbidden,
    AgentGovernanceInputInvalid,
    AgentGovernanceNotFound,
    AgentGovernanceRevisionConflict,
)
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, actor_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.security.context import ActorContext, PrincipalKind

_AUTHORITY_CAPABILITY = "agent.manage_authority"
_READ_CAPABILITY = "agent.read"
_OPERATION = "agent_representations_replace"


@runtime_checkable
class _HasSqlState(Protocol):
    sqlstate: str | None


def _require_human_actor(actor: ActorContext) -> None:
    if actor.principal_kind is not PrincipalKind.HUMAN or actor.recovery_restricted:
        raise AgentGovernanceForbidden("agent Representation administration requires a HUMAN")


def _provenance(value: str) -> str:
    normalized = value.strip()
    if not normalized or len(normalized) > 500:
        raise ValueError("provenance_reference must contain between 1 and 500 characters")
    return normalized


def _raise_db_error(exc: DBAPIError) -> NoReturn:
    sqlstate = exc.orig.sqlstate if isinstance(exc.orig, _HasSqlState) else None
    if sqlstate in {"28000", "42501"}:
        raise AgentGovernanceForbidden("agent Representation authority was denied") from exc
    if sqlstate == "P0002":
        raise AgentGovernanceNotFound("agent profile or Party is not visible") from exc
    if sqlstate == "40001":
        raise AgentGovernanceRevisionConflict("agent authority revision is stale") from exc
    if sqlstate in {"23505", "23514", "55000"}:
        raise AgentGovernanceConflict("agent Representation state conflicts") from exc
    if sqlstate == "22023":
        raise AgentGovernanceInputInvalid("agent Representation input was rejected") from exc
    raise exc


_ACTIVE_SCOPES = """
    SELECT scope_key FROM request_engine.representations
    WHERE organization_id = :org AND principal_id = :principal
      AND represented_party_id = :party AND status = 'active'
      AND valid_from <= clock_timestamp()
      AND (valid_until IS NULL OR valid_until > clock_timestamp())
"""


async def _active_scopes(
    session: AsyncSession, organization_id: UUID, principal_id: UUID, party_id: UUID
) -> tuple[str, ...]:
    rows = await session.execute(
        text(_ACTIVE_SCOPES),
        {"org": organization_id, "principal": principal_id, "party": party_id},
    )
    return tuple(sorted({str(value) for value in rows.scalars()}))


def _result_from_replay(replay: dict[str, object]) -> ReplaceAgentRepresentationsResult:
    def strings(key: str) -> tuple[str, ...]:
        value = replay.get(key)
        if not isinstance(value, list):
            raise RuntimeError(f"completed agent idempotency replay has invalid {key}")
        return tuple(str(item) for item in cast(list[object], value))

    revision = replay.get("authority_revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision <= 0:
        raise RuntimeError("completed agent idempotency replay has invalid authority_revision")
    return ReplaceAgentRepresentationsResult(
        agent_principal_id=UUID(str(replay["agent_principal_id"])),
        authority_party_id=UUID(str(replay["authority_party_id"])),
        authority_revision=revision,
        scopes=strings("scopes"),
        added=strings("added"),
        removed=strings("removed"),
    )


_READ_STATE = """
    SELECT access.permitted, agent.authority_revision
      FROM (SELECT EXISTS (
          SELECT 1 FROM request_engine.principals caller
          JOIN request_engine.principal_authority_grants g
            ON g.organization_id = caller.organization_id AND g.principal_id = caller.id
           AND g.capability_key = 'agent.read' AND g.authority_plane = 'tenant_control'
           AND g.status = 'active'
         WHERE caller.organization_id = :org AND caller.id = :actor AND caller.active
           AND caller.principal_kind = 'human'
      ) AS permitted) access
      LEFT JOIN LATERAL (
          SELECT p.authority_revision
            FROM request_engine.agent_profiles a
            JOIN request_engine.principals p
              ON p.organization_id = a.organization_id AND p.id = a.principal_id
           WHERE access.permitted AND a.organization_id = :org
             AND a.principal_id = :agent AND p.principal_kind = 'agent'
      ) agent ON true
"""

_READ_ROWS = """
    SELECT id, represented_party_id, scope_key, authority_kind, delegable,
           granted_by_principal_id, valid_from, valid_until, revision
      FROM request_engine.representations
     WHERE organization_id = :org AND principal_id = :agent AND status = 'active'
       AND valid_from <= clock_timestamp()
       AND (valid_until IS NULL OR valid_until > clock_timestamp())
     ORDER BY represented_party_id, scope_key, id
"""


class PostgresAgentRepresentations:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def read_agent_representations(
        self, actor: ActorContext, agent_principal_id: UUID
    ) -> AgentRepresentationsState:
        _require_human_actor(actor)
        if not actor.allows(_READ_CAPABILITY):
            raise AgentGovernanceForbidden("agent inspection requires agent.read")
        params = {
            "org": actor.organization_id,
            "actor": actor.principal_id,
            "agent": agent_principal_id,
        }
        async with actor_transaction(self._session_factory, actor) as session:
            state = (await session.execute(text(_READ_STATE), params)).mappings().one()
            if not state["permitted"]:
                raise AgentGovernanceForbidden("agent inspection authority was denied")
            if state["authority_revision"] is None:
                raise AgentGovernanceNotFound("agent is not visible in this tenant")
            rows = (await session.execute(text(_READ_ROWS), params)).mappings().all()
        return AgentRepresentationsState(
            agent_principal_id=agent_principal_id,
            authority_revision=int(state["authority_revision"]),
            representations=tuple(
                StaffRepresentation(
                    representation_id=row["id"],
                    authority_party_id=row["represented_party_id"],
                    scope_key=str(row["scope_key"]),
                    authority_kind=str(row["authority_kind"]),
                    delegable=bool(row["delegable"]),
                    granted_by_principal_id=row["granted_by_principal_id"],
                    valid_from=row["valid_from"],
                    valid_until=row["valid_until"],
                    revision=int(row["revision"]),
                )
                for row in rows
            ),
        )

    async def replace_agent_representations(
        self, actor: ActorContext, command: ReplaceAgentRepresentationsCommand
    ) -> ReplaceAgentRepresentationsResult:
        _require_human_actor(actor)
        if not actor.allows(_AUTHORITY_CAPABILITY):
            raise AgentGovernanceForbidden("agent.manage_authority is absent from actor context")
        if command.expected_authority_revision <= 0:
            raise ValueError("expected_authority_revision must be positive")
        desired = validate_agent_representation_scopes(command.desired_scopes)
        provenance = _provenance(command.provenance_reference)
        idempotency_key = command.idempotency_key.strip()
        if not idempotency_key:
            raise ValueError("idempotency_key is required")
        fingerprint = command_fingerprint(
            _AUTHORITY_CAPABILITY,
            {
                "operation": _OPERATION,
                "agent_principal_id": command.agent_principal_id,
                "authority_party_id": command.authority_party_id,
                "expected_authority_revision": command.expected_authority_revision,
                "desired_scopes": desired,
                "provenance_reference": provenance,
            },
        )
        async with actor_transaction(self._session_factory, actor) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                capability=_AUTHORITY_CAPABILITY,
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
            )
            try:
                # Completed receipts never grant authority to a stale context.
                await session.execute(
                    text("SELECT request_cmd.lock_agent_representation_manager(:agent)"),
                    {"agent": command.agent_principal_id},
                )
            except DBAPIError as exc:
                _raise_db_error(exc)
            if replay is not None:
                return _result_from_replay(replay)
            before = await _active_scopes(
                session,
                actor.organization_id,
                command.agent_principal_id,
                command.authority_party_id,
            )
            try:
                revision = int(
                    (
                        await session.execute(
                            text("""SELECT request_engine.replace_agent_representations(
                            :agent, :party, :expected, :desired, :provenance)"""),
                            {
                                "agent": command.agent_principal_id,
                                "party": command.authority_party_id,
                                "expected": command.expected_authority_revision,
                                "desired": list(desired),
                                "provenance": provenance,
                            },
                        )
                    ).scalar_one()
                )
            except DBAPIError as exc:
                _raise_db_error(exc)
            after = await _active_scopes(
                session,
                actor.organization_id,
                command.agent_principal_id,
                command.authority_party_id,
            )
            result = ReplaceAgentRepresentationsResult(
                agent_principal_id=command.agent_principal_id,
                authority_party_id=command.authority_party_id,
                authority_revision=revision,
                scopes=after,
                added=tuple(sorted(set(after) - set(before))),
                removed=tuple(sorted(set(before) - set(after))),
            )
            await append_audit(
                session,
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                command_name=_AUTHORITY_CAPABILITY,
                aggregate_kind="AgentPrincipal",
                aggregate_id=command.agent_principal_id,
                idempotency_id=idempotency_id,
                details={
                    "action": "representation_replace",
                    "reason_code": "agent_representations_replaced",
                    "subject_kind": "AgentPrincipal",
                    "revision_before": command.expected_authority_revision,
                    "revision_after": revision,
                    "authority_party_id": str(command.authority_party_id),
                    "scopes_added": list(result.added),
                    "scopes_removed": list(result.removed),
                    "provenance_reference": provenance,
                },
            )
            await complete_idempotency(
                session,
                idempotency_id,
                {
                    "agent_principal_id": str(result.agent_principal_id),
                    "authority_party_id": str(result.authority_party_id),
                    "authority_revision": result.authority_revision,
                    "scopes": list(result.scopes),
                    "added": list(result.added),
                    "removed": list(result.removed),
                },
            )
            return result
