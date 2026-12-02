"""Desk order operations of a waiting turn (F7g, ``docs/v3/44-queue-order-facts.md``).

* ``queue_entry_place`` - POST /v1/queue-entries/{id}/place (``queue.place``)
* ``queue_entry_set_priority`` - POST /v1/queue-entries/{id}/priority
  (``queue.set_priority``)
* ``queue_entry_return_to_waiting`` - POST /v1/queue-entries/{id}/return-to-waiting
  (``queue.return_to_waiting``): a called patient who is not at the desk goes back

Both append an immutable fact under the queue lock, bump the entry revision and answer
the entry's derived position. «Subir uno», «bajar uno» and «poner en posición N» are UI
conveniences that compute ``before_queue_entry_id`` from the staff read's
``order_position``.
"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.queue.api.triage_http_support import IdempotencyKey
from request_engine.modules.queue.application.commands.queue_order import (
    PlaceTurnCommand,
    QueueOrderExecutor,
    ReturnToWaitingCommand,
    SetTurnPriorityCommand,
)
from request_engine.modules.queue.contracts.queue_order import QueueOrderResult
from request_engine.modules.queue.domain.turn_ordering import TurnPriority
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability

PriorityKind = Literal["none", "urgent", "preferential", "visitor"]
Reason = Annotated[str | None, Field(min_length=1, max_length=250)]


class PlaceTurnBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    before_queue_entry_id: UUID | None = Field(
        description=("Waiting turn of the same queue and day to stand just before; null = last."),
    )
    expected_revision: int = Field(gt=0)
    reason: Reason = None


class SetTurnPriorityBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    priority: PriorityKind = Field(
        description=(
            "urgent: first, by when it was set; preferential: after due appointments and "
            "before the rest (Ley 352-98, embarazadas, Ley 5-13); visitor: seen between "
            "patients every visitor_every_n_patients; none: back to the base order."
        )
    )
    expected_revision: int = Field(gt=0)
    reason: Reason = None


class ReturnToWaitingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(gt=0)
    placement: Literal["keep_place", "next", "end"] = Field(
        description=(
            "keep_place: the turn's own derived place (admission order and existing desk "
            "facts); next: just before today's current head; end: last."
        )
    )
    reason: Reason = None


class QueueOrderResultView(BaseModel):
    queue_entry_id: UUID
    queue_id: UUID
    status: str
    revision: int = Field(description="The entry's new revision (expected_revision next).")
    action: Literal["place", "set_priority", "return_to_waiting"]
    priority: PriorityKind
    priority_reason: str | None
    position: int | None = Field(description="1-based calling position among today's waiting.")
    before_queue_entry_id: UUID | None
    reason: str | None
    recorded_at: datetime
    placement: Literal["keep_place", "next", "end"] | None = Field(
        default=None, description="return_to_waiting only."
    )

    @classmethod
    def from_contract(cls, result: QueueOrderResult) -> "QueueOrderResultView":
        return cls(
            queue_entry_id=result.queue_entry_id,
            queue_id=result.queue_id,
            status=result.status,
            revision=result.revision,
            action=result.action,  # type: ignore[arg-type]
            priority=result.priority,  # type: ignore[arg-type]
            priority_reason=result.priority_reason,
            position=result.position,
            before_queue_entry_id=result.before_queue_entry_id,
            reason=result.reason,
            recorded_at=result.recorded_at,
            placement=result.placement,  # type: ignore[arg-type]
        )


def create_queue_order_router(
    commands: QueueOrderExecutor,
    actor_resolver: ActorResolver,
) -> APIRouter:
    router = APIRouter(prefix="/v1", tags=["live-queues"])

    async def actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def place(
        queue_entry_id: UUID,
        body: PlaceTurnBody,
        current: Annotated[ActorContext, Depends(actor)],
        idempotency_key: IdempotencyKey,
    ) -> QueueOrderResultView:
        require_capability(current, "queue.place")
        result = await commands.place(
            PlaceTurnCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                queue_entry_id=queue_entry_id,
                before_queue_entry_id=body.before_queue_entry_id,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
                reason=body.reason,
            )
        )
        return QueueOrderResultView.from_contract(result)

    async def set_priority(
        queue_entry_id: UUID,
        body: SetTurnPriorityBody,
        current: Annotated[ActorContext, Depends(actor)],
        idempotency_key: IdempotencyKey,
    ) -> QueueOrderResultView:
        require_capability(current, "queue.set_priority")
        result = await commands.set_priority(
            SetTurnPriorityCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                queue_entry_id=queue_entry_id,
                priority=TurnPriority(body.priority),
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
                reason=body.reason,
            )
        )
        return QueueOrderResultView.from_contract(result)

    async def return_to_waiting(
        queue_entry_id: UUID,
        body: ReturnToWaitingBody,
        current: Annotated[ActorContext, Depends(actor)],
        idempotency_key: IdempotencyKey,
    ) -> QueueOrderResultView:
        require_capability(current, "queue.return_to_waiting")
        result = await commands.return_to_waiting(
            ReturnToWaitingCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                queue_entry_id=queue_entry_id,
                placement=body.placement,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
                reason=body.reason,
            )
        )
        return QueueOrderResultView.from_contract(result)

    add_capability_route(
        router,
        "/queue-entries/{queue_entry_id}/return-to-waiting",
        return_to_waiting,
        capability="queue.return_to_waiting",
        methods=["POST"],
        operation_id="queue_entry_return_to_waiting",
        summary="A called patient who is not at the desk goes back to the waiting line",
        description=(
            "called -> waiting with a return fact; the call is retracted (called_at cleared, "
            "queue.entry_returned.v1). keep_place, next (before today's head) or end. A remote "
            "turn stays remote. Errors: queue_entry_not_called (409), revision_conflict (409)."
        ),
        response_model=QueueOrderResultView,
    )
    add_capability_route(
        router,
        "/queue-entries/{queue_entry_id}/place",
        place,
        capability="queue.place",
        methods=["POST"],
        operation_id="queue_entry_place",
        summary="Move a waiting turn just before another one of today, or to the end",
        description=(
            "Appends a placement fact (the latest per turn wins; the desk always wins over "
            "priority tiers). If the anchor later leaves the waiting line the turn keeps "
            "the position the tiers give it. Errors: queue_entry_not_waiting (409), "
            "queue_anchor_invalid (422), revision_conflict (409)."
        ),
        response_model=QueueOrderResultView,
    )
    add_capability_route(
        router,
        "/queue-entries/{queue_entry_id}/priority",
        set_priority,
        capability="queue.set_priority",
        methods=["POST"],
        operation_id="queue_entry_set_priority",
        summary="Set the closed priority kind of a waiting turn",
        description=(
            "Appends a priority fact (latest wins). A priority newer than the turn's last "
            "placement supersedes that placement. Errors: queue_entry_not_waiting (409), "
            "revision_conflict (409)."
        ),
        response_model=QueueOrderResultView,
    )
    return router
