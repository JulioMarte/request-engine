from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request

from request_engine.modules.queue.adapters.db.triage_commands import PostgresQueueTriageCommands
from request_engine.modules.queue.api.triage_http_support import IdempotencyKey
from request_engine.modules.queue.api.triage_models import QueueTriageResultView, RecallHoldBody
from request_engine.modules.queue.application.commands.triage import RecallHoldCommand
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    admit_inbound_contact,
)


def create_recall_hold_router(
    commands: PostgresQueueTriageCommands,
    actor_resolver: ActorResolver,
) -> APIRouter:
    router = APIRouter()

    async def actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def recall_hold(
        queue_entry_id: UUID,
        body: RecallHoldBody,
        current: Annotated[ActorContext, Depends(actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> QueueTriageResultView:
        require_capability(current, "queue.recall_hold")
        sender = admit_inbound_contact(inbound_contact, current)
        result = await commands.recall_hold(
            RecallHoldCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                queue_entry_id=queue_entry_id,
                condition_kind=body.condition_kind,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
                inbound_contact=sender,
                until_at=body.until_at,
                event_key=body.event_key,
                reason=body.reason,
            )
        )
        return QueueTriageResultView.from_contract(result)

    add_capability_route(
        router,
        "/queue-entries/{queue_entry_id}/recall-hold",
        recall_hold,
        capability="queue.recall_hold",
        methods=["POST"],
        summary="Set a waiting turn aside; it keeps its place",
        description=(
            "Staff: any closed condition kind. With X-RE-Inbound-Contact (holder mode, the "
            "patient's «salgo un momento»): only the sender's own waiting turn, only "
            "until_customer_initiates or until_time at most 180 minutes ahead "
            "(holder_recall_hold_not_allowed 422; another person's turn 403)."
        ),
        response_model=QueueTriageResultView,
    )
    return router
