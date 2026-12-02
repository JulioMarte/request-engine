"""`communications_summary_read`: counts for the owner dashboard (E11)."""

from datetime import datetime, timedelta
from typing import Annotated, Protocol
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel

from request_engine.modules.communications.application.queries.communication_summary import (
    PurposeSummary,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability

MAX_SUMMARY_WINDOW = timedelta(days=92)


class CommunicationSummaryReader(Protocol):
    async def summarize(
        self, organization_id: UUID, window_start: datetime, window_end: datetime
    ) -> tuple[PurposeSummary, ...]: ...


class PurposeSummaryView(BaseModel):
    purpose: str
    total: int
    by_task_status: dict[str, int]
    by_delivery_status: dict[str, int]


class CommunicationSummaryView(BaseModel):
    window_start: datetime
    window_end: datetime
    purposes: tuple[PurposeSummaryView, ...]


def create_summary_router(
    *, reader: CommunicationSummaryReader, actor_resolver: ActorResolver
) -> APIRouter:
    router = APIRouter(prefix="/v1/communications", tags=["communications"])

    async def authenticated_actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def summary(
        window_start: datetime,
        window_end: datetime,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
    ) -> CommunicationSummaryView:
        require_capability(actor, "communications.read_summary")
        if window_start.tzinfo is None or window_end.tzinfo is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "timezone required")
        if window_end <= window_start or window_end - window_start > MAX_SUMMARY_WINDOW:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "window_end must be after window_start and at most 92 days later",
            )
        response.headers["Cache-Control"] = "no-store"
        items = await reader.summarize(actor.organization_id, window_start, window_end)
        return CommunicationSummaryView(
            window_start=window_start,
            window_end=window_end,
            purposes=tuple(
                PurposeSummaryView(
                    purpose=item.purpose,
                    total=item.total,
                    by_task_status=item.by_task_status,
                    by_delivery_status=item.by_delivery_status,
                )
                for item in items
            ),
        )

    add_capability_route(
        router,
        "/summary",
        summary,
        capability="communications.read_summary",
        methods=["GET"],
        operation_id="communications_summary_read",
        summary="Confirmations, reminders and attendance requests sent in a period",
        description=(
            "Counts of this business's transactional communications whose scheduled send "
            "time falls in [window_start, window_end) (at most 92 days), by purpose, task "
            "status (pending, delivering, completed, cancelled, failed) and latest delivery "
            "status (attempting, accepted, delivered, failed, ambiguous, not_attempted). "
            "No message content or recipient is returned."
        ),
        response_model=CommunicationSummaryView,
    )
    return router
