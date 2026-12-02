from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request

from request_engine.modules.queue.adapters.db.triage_commands import PostgresQueueTriageCommands
from request_engine.modules.queue.api.triage_http_support import IdempotencyKey
from request_engine.modules.queue.api.triage_models import (
    QueueTriageResultView,
    ReleaseRecallHoldBody,
)
from request_engine.modules.queue.application.commands.triage import ReleaseRecallHoldCommand
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    admit_inbound_contact,
)


def create_release_recall_hold_router(
    commands: PostgresQueueTriageCommands,
    actor_resolver: ActorResolver,
) -> APIRouter:
    router = APIRouter()

    async def actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def release_recall_hold(
        queue_entry_id: UUID,
        body: ReleaseRecallHoldBody,
        current: Annotated[ActorContext, Depends(actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> QueueTriageResultView:
        require_capability(current, "queue.release_recall_hold")
        sender = admit_inbound_contact(inbound_contact, current)
        result = await commands.release_recall_hold(
            ReleaseRecallHoldCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                queue_entry_id=queue_entry_id,
                hold_id=body.hold_id,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
                inbound_contact=sender,
            )
        )
        return QueueTriageResultView.from_contract(result)

    add_capability_route(
        router,
        "/queue-entries/{queue_entry_id}/recall-hold/release",
        release_recall_hold,
        capability="queue.release_recall_hold",
        methods=["POST"],
        summary="Return a set-aside turn to its original place",
        description=(
            "With X-RE-Inbound-Contact (holder mode, «ya volví»): only the sender's own turn "
            "and only an until_customer_initiates or until_time hold; the hold id and "
            "expected_revision come from queue_ticket_status / queue_tickets_list_mine."
        ),
        response_model=QueueTriageResultView,
    )
    return router
