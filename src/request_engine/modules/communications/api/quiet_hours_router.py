from datetime import time
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from request_engine.modules.communications.application.commands import (
    set_quiet_hours as quiet_commands,
)
from request_engine.modules.communications.domain.quiet_hours import valid_timezone
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability

IdempotencyKey = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, max_length=250),
]


class SetQuietHoursBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authority_party_id: UUID
    enabled: bool
    local_start: time = Field(default=time(21, 0), description="Local wall clock, e.g. 21:00")
    local_end: time = Field(default=time(7, 0), description="Local wall clock, e.g. 07:00")
    timezone: str | None = Field(
        default=None,
        max_length=64,
        description="IANA zone for tasks without a Location/organization timezone.",
    )
    expected_revision: int = Field(ge=0)

    @field_validator("local_start", "local_end")
    @classmethod
    def _local(cls, value: time) -> time:
        if value.tzinfo is not None:
            raise ValueError("quiet hours are local wall-clock times without offset")
        return value

    @field_validator("timezone")
    @classmethod
    def _zone(cls, value: str | None) -> str | None:
        if value is not None and not valid_timezone(value):
            raise ValueError("timezone must be an IANA time zone name")
        return value

    @model_validator(mode="after")
    def _window(self) -> "SetQuietHoursBody":
        if self.local_start == self.local_end:
            raise ValueError("quiet window start and end must differ")
        return self


class QuietHoursView(BaseModel):
    configured: bool
    enabled: bool
    local_start: time
    local_end: time
    timezone: str | None
    revision: int


class QuietHoursParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    authority_party_id: UUID


def _view(state: quiet_commands.QuietHoursState) -> QuietHoursView:
    return QuietHoursView(
        configured=state.configured,
        enabled=state.enabled,
        local_start=state.local_start,
        local_end=state.local_end,
        timezone=state.timezone,
        revision=state.revision,
    )


def create_quiet_hours_router(
    *,
    handler: quiet_commands.SetQuietHoursHandler,
    reader: quiet_commands.QuietHoursReader,
    actor_resolver: ActorResolver,
) -> APIRouter:
    router = APIRouter(prefix="/v1/communications", tags=["communications"])

    async def actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def set_quiet_hours(
        body: SetQuietHoursBody,
        idempotency_key: IdempotencyKey,
        current: Annotated[ActorContext, Depends(actor)],
    ) -> QuietHoursView:
        """Configure the quiet window for patient notices (or switch it off).

        Requires current operations.manage_profile Party authority. Unconfigured
        organizations use the enabled 21:00-07:00 default (revision 0). Dispatches that
        would fall inside the window move to its end: follow-up recalls and business
        change/cancellation notices always; reminders and confirmations only while the
        new time is still before the appointment and the task expiry. Retry an
        uncertain result with the same Idempotency-Key and unchanged body.
        """
        require_capability(current, "communications.configure")
        state = await quiet_commands.set_quiet_hours(
            handler,
            quiet_commands.SetQuietHoursCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                authority_party_id=body.authority_party_id,
                enabled=body.enabled,
                local_start=body.local_start,
                local_end=body.local_end,
                timezone=body.timezone,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
            ),
        )
        return _view(state)

    async def read_quiet_hours(
        params: Annotated[QuietHoursParams, Query()],
        response: Response,
        current: Annotated[ActorContext, Depends(actor)],
    ) -> QuietHoursView:
        """Read the effective quiet window (the default when unconfigured, revision 0).

        Requires current operations.manage_profile Party authority. Use the revision as
        expected_revision on the matching PUT.
        """
        require_capability(current, "communications.read_configuration")
        state = await reader.read_quiet_hours(
            quiet_commands.QuietHoursQuery(
                current.organization_id, current.principal_id, params.authority_party_id
            )
        )
        response.headers["Cache-Control"] = "no-store"
        return _view(state)

    add_capability_route(
        router,
        "/quiet-hours",
        set_quiet_hours,
        capability="communications.configure",
        methods=["PUT"],
        operation_id="communications_configure_quiet_hours",
        response_model=QuietHoursView,
    )
    add_capability_route(
        router,
        "/quiet-hours",
        read_quiet_hours,
        capability="communications.read_configuration",
        methods=["GET"],
        operation_id="communications_quiet_hours_get",
        response_model=QuietHoursView,
    )
    return router
