"""A person's notification preferences (N2): holder by chat and staff operations.

| operationId | route | capability |
|---|---|---|
| communications_preferences_list_mine | GET /v1/communications/preferences/mine | communications.preferences_read_own |
| communications_preference_set_mine | PUT /v1/communications/preferences/mine/{category} | communications.preferences_set_own |
| communications_preferences_read | GET /v1/communications/parties/{party_id}/preferences | communications.preferences_read |
| communications_preference_set | PUT /v1/communications/parties/{party_id}/preferences/{category} | communications.preferences_manage |
"""  # noqa: E501

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.communications.application.commands import (
    communication_preferences as preference_commands,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContact,
    InboundContactHeader,
    admit_inbound_contact,
)

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=250)]
CategoryPath = Literal["billing", "reminders", "promotional", "transactional"]
ChannelName = Literal["*", "whatsapp", "sms", "email", "phone", "voice"]


class SetMyPreferenceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    opted_in: bool
    channel: ChannelName = Field(default="*", description="'*' = the whole category.")
    evidence: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="E.g. the inbound message id where the person said it.",
    )


class SetPartyPreferenceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    opted_in: bool
    channel: ChannelName = "*"
    consent_source: Literal["staff", "integration", "import"] = "staff"
    evidence: str | None = Field(default=None, min_length=1, max_length=500)


class PreferenceChoiceView(BaseModel):
    channel: str
    opted_in: bool
    consent_source: str
    consent_at: datetime
    evidence: str | None
    revision: int


class CategoryPreferenceView(BaseModel):
    category: str
    receives: bool = Field(description="False when the whole category is refused.")
    choices: tuple[PreferenceChoiceView, ...]


class PartyPreferencesView(BaseModel):
    party_id: UUID
    categories: tuple[CategoryPreferenceView, ...]


class MyPreferencesView(BaseModel):
    parties: tuple[PartyPreferencesView, ...]


def _party_view(value: preference_commands.PartyPreferences) -> PartyPreferencesView:
    return PartyPreferencesView(
        party_id=value.party_id,
        categories=tuple(
            CategoryPreferenceView(
                category=item.category,
                receives=item.receives,
                choices=tuple(
                    PreferenceChoiceView(
                        channel=choice.channel,
                        opted_in=choice.opted_in,
                        consent_source=choice.consent_source,
                        consent_at=choice.consent_at,
                        evidence=choice.evidence,
                        revision=choice.revision,
                    )
                    for choice in item.choices
                ),
            )
            for item in value.categories
        ),
    )


def create_preferences_router(
    *, handler: preference_commands.PreferenceHandler, actor_resolver: ActorResolver
) -> APIRouter:
    router = APIRouter(prefix="/v1/communications", tags=["communications"])

    async def actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    def sender_of(raw: str | None, current: ActorContext) -> InboundContact:
        sender = admit_inbound_contact(raw, current)
        if sender is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="inbound_contact_required: send X-RE-Inbound-Contact for the sender",
            )
        return sender

    async def list_mine(
        current: Annotated[ActorContext, Depends(actor)],
        response: Response,
        inbound_contact: InboundContactHeader = None,
    ) -> MyPreferencesView:
        """The attested sender's own preferences, per Party the sender currently is
        (possession-verified own contact point; Representations do not count)."""
        require_capability(current, "communications.preferences_read_own")
        found = await handler.list_mine(current, sender_of(inbound_contact, current))
        response.headers["Cache-Control"] = "no-store"
        return MyPreferencesView(parties=tuple(_party_view(item) for item in found))

    async def set_mine(
        category: CategoryPath,
        body: SetMyPreferenceBody,
        idempotency_key: IdempotencyKey,
        current: Annotated[ActorContext, Depends(actor)],
        inbound_contact: InboundContactHeader = None,
    ) -> MyPreferencesView:
        """The person opts in or out by chat («no me manden avisos de pago»): recorded
        for every Party the sender currently is, consent source patient_chat, evidence =
        the attested sender (+ the given message id). Transactional notices cannot be
        switched off (422 preference_category_not_switchable). Retry with the same
        Idempotency-Key and body."""
        require_capability(current, "communications.preferences_set_own")
        sender = sender_of(inbound_contact, current)
        found = await handler.set_mine(
            current,
            sender,
            preference_commands.checked(
                preference_commands.PreferenceChoice(
                    category=category,
                    channel=body.channel,
                    opted_in=body.opted_in,
                    consent_source="patient_chat",
                    evidence=body.evidence,
                    idempotency_key=idempotency_key,
                )
            ),
        )
        return MyPreferencesView(parties=tuple(_party_view(item) for item in found))

    async def read_party(
        party_id: UUID, current: Annotated[ActorContext, Depends(actor)], response: Response
    ) -> PartyPreferencesView:
        """A client's notification preferences (staff, or the agent under a delegation)."""
        require_capability(current, "communications.preferences_read")
        found = await handler.read_for_party(current, party_id)
        response.headers["Cache-Control"] = "no-store"
        return _party_view(found)

    async def set_party(
        party_id: UUID,
        category: CategoryPath,
        body: SetPartyPreferenceBody,
        idempotency_key: IdempotencyKey,
        current: Annotated[ActorContext, Depends(actor)],
    ) -> PartyPreferencesView:
        """Record a client's choice as staff (or as imported/integrated consent).
        Transactional notices cannot be switched off."""
        require_capability(current, "communications.preferences_manage")
        found = await handler.set_for_party(
            current,
            party_id,
            preference_commands.checked(
                preference_commands.PreferenceChoice(
                    category=category,
                    channel=body.channel,
                    opted_in=body.opted_in,
                    consent_source=body.consent_source,
                    evidence=body.evidence,
                    idempotency_key=idempotency_key,
                )
            ),
        )
        return _party_view(found)

    add_capability_route(
        router,
        "/preferences/mine",
        list_mine,
        capability="communications.preferences_read_own",
        methods=["GET"],
        operation_id="communications_preferences_list_mine",
        response_model=MyPreferencesView,
    )
    add_capability_route(
        router,
        "/preferences/mine/{category}",
        set_mine,
        capability="communications.preferences_set_own",
        methods=["PUT"],
        operation_id="communications_preference_set_mine",
        response_model=MyPreferencesView,
    )
    add_capability_route(
        router,
        "/parties/{party_id}/preferences",
        read_party,
        capability="communications.preferences_read",
        methods=["GET"],
        operation_id="communications_preferences_read",
        response_model=PartyPreferencesView,
    )
    add_capability_route(
        router,
        "/parties/{party_id}/preferences/{category}",
        set_party,
        capability="communications.preferences_manage",
        methods=["PUT"],
        operation_id="communications_preference_set",
        response_model=PartyPreferencesView,
    )
    return router
