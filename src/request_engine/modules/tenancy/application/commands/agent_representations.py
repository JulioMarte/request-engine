"""Delegation of exact business-Party operational Representation scopes to an AGENT.

A business agent holding configuration capabilities (for example ``catalog.manage``)
still needs an exact active ``operations.manage_*`` Representation of the business
Party. Only a current HUMAN ``agent.manage_authority`` manager may grant one, only for
scopes it holds through a delegable Representation of the same Party, and the rows
written are never delegable. The agent vocabulary is closed and excludes
``operations.manage_discovery``; nothing here confers authority over Representations.
"""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.tenancy.application.commands.staff_representations import (
    StaffRepresentation,
)
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.operational_authority import (
    MANAGE_COMMERCIAL_TERMS_SCOPE,
    MANAGE_CONTEXTUAL_SUPPLY_SCOPE,
    MANAGE_OPERATIONAL_PROFILE_SCOPE,
)

AGENT_REPRESENTATION_SCOPES: frozenset[str] = frozenset(
    {
        MANAGE_OPERATIONAL_PROFILE_SCOPE,
        MANAGE_CONTEXTUAL_SUPPLY_SCOPE,
        MANAGE_COMMERCIAL_TERMS_SCOPE,
    }
)


def validate_agent_representation_scopes(scopes: tuple[str, ...]) -> tuple[str, ...]:
    if len(set(scopes)) != len(scopes):
        raise ValueError("desired_scopes must not contain duplicates")
    unknown = sorted(set(scopes) - AGENT_REPRESENTATION_SCOPES)
    if unknown:
        raise ValueError(f"unsupported agent Representation scope: {', '.join(unknown)}")
    return tuple(sorted(scopes))


@dataclass(frozen=True, slots=True)
class ReplaceAgentRepresentationsCommand:
    agent_principal_id: UUID
    authority_party_id: UUID
    expected_authority_revision: int
    desired_scopes: tuple[str, ...]
    provenance_reference: str
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class AgentRepresentationsState:
    agent_principal_id: UUID
    authority_revision: int
    representations: tuple[StaffRepresentation, ...]


@dataclass(frozen=True, slots=True)
class ReplaceAgentRepresentationsResult:
    agent_principal_id: UUID
    authority_party_id: UUID
    authority_revision: int
    scopes: tuple[str, ...]
    added: tuple[str, ...]
    removed: tuple[str, ...]


class AgentRepresentationCommands(Protocol):
    async def read_agent_representations(
        self, actor: ActorContext, agent_principal_id: UUID
    ) -> AgentRepresentationsState: ...

    async def replace_agent_representations(
        self, actor: ActorContext, command: ReplaceAgentRepresentationsCommand
    ) -> ReplaceAgentRepresentationsResult: ...
