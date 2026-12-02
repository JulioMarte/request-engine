from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.tenancy.api.party_registry_dependencies import IdempotencyKey
from request_engine.modules.tenancy.application.commands.agent_representations import (
    AgentRepresentationCommands,
    ReplaceAgentRepresentationsCommand,
)
from request_engine.modules.tenancy.application.errors import (
    AgentGovernanceForbidden,
    AgentGovernanceInputInvalid,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext, PrincipalKind
from request_engine.platform.security.http import require_capability


class AgentRepresentationsReplaceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_authority_revision: int = Field(
        ge=1, description="Current agent authority_revision (GET /v1/agents/{id})."
    )
    desired_scopes: list[str] = Field(
        max_length=3,
        description=(
            "Complete desired set; any of operations.manage_profile, "
            "operations.manage_supply, operations.manage_terms. [] revokes all."
        ),
    )
    provenance_reference: str = Field(min_length=1, max_length=500)


class AgentRepresentationsReplaceView(BaseModel):
    agent_principal_id: UUID
    authority_party_id: UUID
    authority_revision: int
    scopes: list[str]
    added: list[str]
    removed: list[str]


class AgentRepresentationView(BaseModel):
    representation_id: UUID
    authority_party_id: UUID
    scope_key: str
    authority_kind: str
    delegable: bool
    granted_by_principal_id: UUID | None
    valid_from: datetime
    valid_until: datetime | None
    revision: int


class AgentRepresentationsView(BaseModel):
    agent_principal_id: UUID
    authority_revision: int
    representations: list[AgentRepresentationView]


def add_agent_representation_routes(
    router: APIRouter,
    *,
    commands: AgentRepresentationCommands,
    authenticated_actor: Callable[[Request], Awaitable[ActorContext]],
) -> None:
    def authorize(actor: ActorContext, capability: str) -> None:
        require_capability(actor, capability)
        if actor.principal_kind is not PrincipalKind.HUMAN:
            raise AgentGovernanceForbidden("agent Representation operations require a HUMAN")

    async def read_representations(
        agent_principal_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
    ) -> AgentRepresentationsView:
        authorize(actor, "agent.read")
        response.headers["Cache-Control"] = "no-store"
        state = await commands.read_agent_representations(actor, agent_principal_id)
        return AgentRepresentationsView(
            agent_principal_id=state.agent_principal_id,
            authority_revision=state.authority_revision,
            representations=[
                AgentRepresentationView(
                    representation_id=item.representation_id,
                    authority_party_id=item.authority_party_id,
                    scope_key=item.scope_key,
                    authority_kind=item.authority_kind,
                    delegable=item.delegable,
                    granted_by_principal_id=item.granted_by_principal_id,
                    valid_from=item.valid_from,
                    valid_until=item.valid_until,
                    revision=item.revision,
                )
                for item in state.representations
            ],
        )

    async def replace_representations(
        agent_principal_id: UUID,
        authority_party_id: UUID,
        body: AgentRepresentationsReplaceBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> AgentRepresentationsReplaceView:
        authorize(actor, "agent.manage_authority")
        try:
            result = await commands.replace_agent_representations(
                actor,
                ReplaceAgentRepresentationsCommand(
                    agent_principal_id=agent_principal_id,
                    authority_party_id=authority_party_id,
                    expected_authority_revision=body.expected_authority_revision,
                    desired_scopes=tuple(body.desired_scopes),
                    provenance_reference=body.provenance_reference,
                    idempotency_key=idempotency_key,
                ),
            )
        except ValueError as exc:
            raise AgentGovernanceInputInvalid(str(exc)) from None
        return AgentRepresentationsReplaceView(
            agent_principal_id=result.agent_principal_id,
            authority_party_id=result.authority_party_id,
            authority_revision=result.authority_revision,
            scopes=list(result.scopes),
            added=list(result.added),
            removed=list(result.removed),
        )

    add_capability_route(
        router,
        "/{agent_principal_id}/representations",
        read_representations,
        methods=["GET"],
        capability="agent.read",
        operation_id="agent_representations_list",
        response_model=AgentRepresentationsView,
    )
    add_capability_route(
        router,
        "/{agent_principal_id}/representations/{authority_party_id}",
        replace_representations,
        methods=["PUT"],
        capability="agent.manage_authority",
        operation_id="agent_manage_representations",
        response_model=AgentRepresentationsReplaceView,
    )
