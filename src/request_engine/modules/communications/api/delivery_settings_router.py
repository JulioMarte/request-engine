"""``communications_delivery_settings_read|replace``: the business's delivery settings."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.communications.application.commands import (
    replace_delivery_settings as settings_commands,
)
from request_engine.modules.communications.domain.delivery_settings import SenderRule
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=250)]
ChannelName = Literal["whatsapp", "sms", "email", "phone", "voice"]


class ChannelSettingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


def _no_channels() -> dict[ChannelName, ChannelSettingBody]:
    return {}


class SenderRuleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: Literal["transactional", "billing", "reminders", "promotional"] | None = None
    purpose: str | None = Field(default=None, min_length=1, max_length=64)
    sender_hint: str = Field(
        min_length=1,
        max_length=128,
        description="Opaque inbox/connection reference owned by apps/channels.",
    )


def _no_senders() -> list[SenderRuleBody]:
    return []


class ReplaceDeliverySettingsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authority_party_id: UUID
    expected_revision: int = Field(ge=0)
    channels: dict[ChannelName, ChannelSettingBody] = Field(
        default_factory=_no_channels,
        description="Channels not named keep their default (voice off, the rest on).",
    )
    attendance_call_after_minutes: int | None = Field(
        default=None,
        ge=5,
        le=1440,
        description="Minutes after the attendance question before the call (default 60).",
    )
    daily_cap_per_person: int | None = Field(
        default=None,
        ge=1,
        le=20,
        description=(
            "Notices per person per day before optional steps yield to more urgent "
            "ones (default 5)."
        ),
    )
    senders: list[SenderRuleBody] = Field(
        default_factory=_no_senders,
        max_length=32,
        description=(
            "Sender per category or purpose (exactly one of them per rule); a purpose rule "
            "wins over its category. Absent = apps/channels' own rule."
        ),
    )


class SenderRuleView(BaseModel):
    category: str | None
    purpose: str | None
    sender_hint: str


class ChannelSettingView(BaseModel):
    enabled: bool


class DeliverySettingsView(BaseModel):
    configured: bool
    revision: int
    channels: dict[str, ChannelSettingView]
    attendance_call_after_minutes: int
    daily_cap_per_person: int
    senders: list[SenderRuleView]


class DeliverySettingsParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    authority_party_id: UUID


def _view(state: settings_commands.DeliverySettingsState) -> DeliverySettingsView:
    return DeliverySettingsView.model_validate(
        {"configured": state.configured, "revision": state.revision, **state.settings.as_data()}
    )


def create_delivery_settings_router(
    *, handler: settings_commands.DeliverySettingsHandler, actor_resolver: ActorResolver
) -> APIRouter:
    router = APIRouter(prefix="/v1/communications", tags=["communications"])

    async def actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def replace(
        body: ReplaceDeliverySettingsBody,
        idempotency_key: IdempotencyKey,
        current: Annotated[ActorContext, Depends(actor)],
    ) -> DeliverySettingsView:
        """Replace the business's delivery settings (whole document).

        Requires current operations.manage_profile Party authority. Unconfigured
        businesses use the defaults (revision 0): every channel on except voice. A step
        pinned to a switched-off channel (the unanswered-attendance call on voice) is
        skipped with reason channel_disabled when it fires. Retry an uncertain result
        with the same Idempotency-Key and unchanged body.
        """
        require_capability(current, "communications.configure")
        state = await settings_commands.replace_delivery_settings(
            handler,
            settings_commands.ReplaceDeliverySettingsCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                authority_party_id=body.authority_party_id,
                channels={key: value.enabled for key, value in body.channels.items()},
                attendance_call_after_minutes=body.attendance_call_after_minutes,
                daily_cap_per_person=body.daily_cap_per_person,
                senders=tuple(
                    SenderRule(rule.category, rule.purpose, rule.sender_hint)
                    for rule in body.senders
                ),
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
            ),
        )
        return _view(state)

    async def read(
        params: Annotated[DeliverySettingsParams, Query()],
        response: Response,
        current: Annotated[ActorContext, Depends(actor)],
    ) -> DeliverySettingsView:
        """Read the effective delivery settings (defaults when unconfigured, revision 0).

        Requires current operations.manage_profile Party authority. Use the revision as
        expected_revision on the matching PUT.
        """
        require_capability(current, "communications.read_configuration")
        state = await handler.read_delivery_settings(
            settings_commands.DeliverySettingsQuery(
                current.organization_id, current.principal_id, params.authority_party_id
            )
        )
        response.headers["Cache-Control"] = "no-store"
        return _view(state)

    add_capability_route(
        router,
        "/delivery-settings",
        replace,
        capability="communications.configure",
        methods=["PUT"],
        operation_id="communications_delivery_settings_replace",
        response_model=DeliverySettingsView,
    )
    add_capability_route(
        router,
        "/delivery-settings",
        read,
        capability="communications.read_configuration",
        methods=["GET"],
        operation_id="communications_delivery_settings_read",
        response_model=DeliverySettingsView,
    )
    return router
