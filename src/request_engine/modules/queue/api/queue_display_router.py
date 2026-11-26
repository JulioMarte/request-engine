"""Waiting-room screen surfaces of a queue (owner decision 2026-11-26).

* ``queue_display_settings_set`` - PUT /v1/queues/{id}/display-settings (``queue.configure``)
* ``queue_display_read`` - GET /v1/queues/{id}/display (``queue.display_read``)

The display read is what a television in the room may show; it is granted alone to a
display-only INTEGRATION Principal that the app holds server-side.
"""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.queue.application.commands.set_queue_display_settings import (
    QueueDisplaySettingsState,
    SetQueueDisplaySettingsCommand,
    SetQueueDisplaySettingsHandler,
    set_queue_display_settings,
)
from request_engine.modules.queue.application.queries.read_queue_display import (
    QueueDisplay,
    QueueDisplayReader,
)
from request_engine.modules.queue.domain.display import DisplaySettingsInvalid, display_settings
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=250)]


class QueueDisplaySettingsBody(BaseModel):
    """Full replacement: every setting is sent (null clears a nullable one)."""

    model_config = ConfigDict(extra="forbid")

    authority_party_id: UUID
    expected_revision: int = Field(gt=0, description="The queue revision last read.")
    resource_id: UUID | None = Field(
        description="The doctor of the queue (an active Resource of this business); null = none."
    )
    display_code: str | None = Field(
        pattern=r"^[A-Z]{1,2}$",
        description=(
            "1-2 capital letters shown before the number («B7»); null = the bare number. "
            "Unique among the business's active queues (409 queue_display_code_taken)."
        ),
    )
    room_label: str | None = Field(
        max_length=40, description="Where the patient goes («Consultorio 3»); null = not shown."
    )
    ticket_numbering: Literal["per_session", "per_day"] = Field(
        description=(
            "per_session: numbers restart in every session (tanda). per_day: one number for "
            "the whole day across sessions (for a waiting-room screen). Applies to turns "
            "numbered from now on."
        )
    )
    display_names: Literal["none", "short"] = Field(
        description=(
            "none: the screen shows only the code. short: code and a short name computed by "
            "the engine («Rosa P.»); the owner's decision (Ley 172-13)."
        )
    )


class QueueDisplaySettingsView(BaseModel):
    queue_id: UUID
    resource_id: UUID | None
    display_code: str | None
    room_label: str | None
    ticket_numbering: Literal["per_session", "per_day"]
    display_names: Literal["none", "short"]
    active: bool
    revision: int

    @classmethod
    def from_state(cls, state: QueueDisplaySettingsState) -> "QueueDisplaySettingsView":
        return cls.model_validate(
            {
                "queue_id": state.queue_id,
                "resource_id": state.resource_id,
                "display_code": state.display_code,
                "room_label": state.room_label,
                "ticket_numbering": state.ticket_numbering,
                "display_names": state.display_names,
                "active": state.active,
                "revision": state.revision,
            }
        )


class DisplayCalledTurnView(BaseModel):
    ticket_code: str
    called_at: datetime
    room_label: str | None
    short_name: str | None


class DisplayNextTurnView(BaseModel):
    ticket_code: str
    short_name: str | None


class DisplayDelayView(BaseModel):
    starts_at: datetime


class QueueDisplayView(BaseModel):
    """What a screen in the waiting room may show; never a full name, phone, document,
    reason or priority kind."""

    queue_id: UUID
    display_name: str
    display_code: str | None
    room_label: str | None
    resource_display_name: str | None = Field(description="The queue's doctor, if set.")
    location_name: str | None
    timezone: str
    service_date: date
    open: bool = Field(description="Active queue and today not closed.")
    starts_at: datetime | None = Field(
        description="Planned start of the current or next session today (else the opening)."
    )
    delay: DisplayDelayView | None = Field(description="A later start reported by the desk.")
    called: list[DisplayCalledTurnView] = Field(
        description="Today's called turns, most recent first, at most 5."
    )
    next: list[DisplayNextTurnView] = Field(
        description="Waiting turns already in the room, in calling order, at most 5."
    )
    waiting_count: int = Field(description="Waiting turns of today already in the room.")
    in_service_count: int
    served_count: int = Field(description="Turns completed today.")
    generated_at: datetime

    @classmethod
    def from_contract(cls, item: QueueDisplay) -> "QueueDisplayView":
        return cls(
            queue_id=item.queue_id,
            display_name=item.display_name,
            display_code=item.display_code,
            room_label=item.room_label,
            resource_display_name=item.resource_display_name,
            location_name=item.location_name,
            timezone=item.timezone,
            service_date=item.service_date,
            open=item.open,
            starts_at=item.starts_at,
            delay=(
                DisplayDelayView(starts_at=item.delay_starts_at)
                if item.delay_starts_at is not None
                else None
            ),
            called=[
                DisplayCalledTurnView(
                    ticket_code=turn.ticket_code,
                    called_at=turn.called_at,
                    room_label=turn.room_label,
                    short_name=turn.short_name,
                )
                for turn in item.called
            ],
            next=[
                DisplayNextTurnView(ticket_code=turn.ticket_code, short_name=turn.short_name)
                for turn in item.next
            ],
            waiting_count=item.waiting_count,
            in_service_count=item.in_service_count,
            served_count=item.served_count,
            generated_at=item.generated_at,
        )


def create_queue_display_router(
    *,
    settings_handler: SetQueueDisplaySettingsHandler,
    reader: QueueDisplayReader,
    actor_resolver: ActorResolver,
) -> APIRouter:
    router = APIRouter(prefix="/v1/queues", tags=["queue-display"])

    async def actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def set_settings(
        queue_id: UUID,
        body: QueueDisplaySettingsBody,
        idempotency_key: IdempotencyKey,
        current: Annotated[ActorContext, Depends(actor)],
    ) -> QueueDisplaySettingsView:
        require_capability(current, "queue.configure")
        try:
            settings = display_settings(
                display_code=body.display_code,
                room_label=body.room_label,
                ticket_numbering=body.ticket_numbering,
                display_names=body.display_names,
            )
        except DisplaySettingsInvalid as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
        state = await set_queue_display_settings(
            settings_handler,
            SetQueueDisplaySettingsCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                authority_party_id=body.authority_party_id,
                queue_id=queue_id,
                expected_revision=body.expected_revision,
                resource_id=body.resource_id,
                settings=settings,
                idempotency_key=idempotency_key,
            ),
        )
        return QueueDisplaySettingsView.from_state(state)

    async def read_display(
        queue_id: UUID,
        response: Response,
        current: Annotated[ActorContext, Depends(actor)],
    ) -> QueueDisplayView:
        """Unknown and another business's queues are both 404 queue_not_found."""
        require_capability(current, "queue.display_read")
        response.headers["Cache-Control"] = "no-store"
        return QueueDisplayView.from_contract(
            await reader.queue_display(current.organization_id, queue_id)
        )

    add_capability_route(
        router,
        "/{queue_id}/display-settings",
        set_settings,
        capability="queue.configure",
        methods=["PUT"],
        operation_id="queue_display_settings_set",
        owner="queue",
        response_model=QueueDisplaySettingsView,
    )
    add_capability_route(
        router,
        "/{queue_id}/display",
        read_display,
        capability="queue.display_read",
        methods=["GET"],
        operation_id="queue_display_read",
        owner="queue",
        response_model=QueueDisplayView,
        tool_audiences=("operator", "system"),
    )
    return router
