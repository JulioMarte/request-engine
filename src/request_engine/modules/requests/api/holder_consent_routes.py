"""Holder-secretary consent surfaces: ask by the holder's number (E3), list mine (E4)."""

from collections.abc import Awaitable, Callable
from datetime import date, datetime, time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.requests.api.router import IdempotencyKey
from request_engine.modules.requests.application.commands.third_party_consent import (
    MAX_CONSENT_MINUTES,
    MIN_CONSENT_MINUTES,
    RequestConsentByHolderContactCommand,
    ThirdPartyConsentCommands,
    request_consent_by_holder_contact,
)
from request_engine.modules.requests.application.errors import ConsentRequestInvalid
from request_engine.modules.requests.contracts.third_party_consent import (
    PendingThirdPartyConsent,
    ThirdPartyConsentAction,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    InboundContactInvalid,
    admit_inbound_contact,
    parse_inbound_contact,
)


class ConsentHintBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    local_date: date
    offering_key: str | None = Field(default=None, min_length=1, max_length=160)


class DesiredLocalTimeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    local_date: date
    local_time: time


class RequestConsentByHolderContactBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    holder_contact: str = Field(min_length=3, max_length=320, examples=["whatsapp:+18095550101"])
    hint: ConsentHintBody
    action: Literal["cancel", "reschedule"]
    desired: DesiredLocalTimeBody | None = None
    requester_display_name: str = Field(min_length=1, max_length=120)
    reason: str | None = Field(default=None, min_length=1, max_length=500)
    expires_in_minutes: int = Field(default=24 * 60, ge=MIN_CONSENT_MINUTES, le=MAX_CONSENT_MINUTES)


class ConsentAcceptedView(BaseModel):
    status: Literal["accepted"] = "accepted"


class PendingConsentAppointmentView(BaseModel):
    reservation_id: UUID
    start_at: datetime
    offering_display_name: str


class PendingConsentDesiredView(BaseModel):
    local_date: str
    local_time: str


class PendingConsentView(BaseModel):
    consent_request_id: UUID
    expected_revision: int
    action: str
    requester_display_name: str | None
    appointment: PendingConsentAppointmentView
    proposed_start_at: datetime | None
    desired: PendingConsentDesiredView | None
    expires_at: datetime

    @classmethod
    def from_contract(cls, item: PendingThirdPartyConsent) -> "PendingConsentView":
        desired = (
            PendingConsentDesiredView(
                local_date=item.desired_local_date, local_time=item.desired_local_time
            )
            if item.desired_local_date is not None and item.desired_local_time is not None
            else None
        )
        return cls(
            consent_request_id=item.id,
            expected_revision=item.revision,
            action=item.action.value,
            requester_display_name=item.requester_display_name,
            appointment=PendingConsentAppointmentView(
                reservation_id=item.reservation_id,
                start_at=item.appointment_start_at,
                offering_display_name=item.offering_display_name,
            ),
            proposed_start_at=item.proposed_start_at,
            desired=desired,
            expires_at=item.expires_at,
        )


def _sender_required() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="inbound_contact_required: send X-RE-Inbound-Contact for the sender",
    )


def add_holder_consent_routes(
    router: APIRouter,
    *,
    commands: ThirdPartyConsentCommands,
    authenticated_actor: Callable[[Request], Awaitable[ActorContext]],
) -> None:
    async def request_by_holder_contact(
        body: RequestConsentByHolderContactBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> ConsentAcceptedView:
        require_capability(actor, "requests.request_third_party_consent")
        requester = admit_inbound_contact(inbound_contact, actor)
        if requester is None:
            raise _sender_required()
        try:
            holder = parse_inbound_contact(body.holder_contact)
        except InboundContactInvalid as exc:
            raise ConsentRequestInvalid(f"holder_contact: {exc}") from None
        await request_consent_by_holder_contact(
            commands,
            RequestConsentByHolderContactCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                holder_contact=holder,
                requester_contact=requester,
                local_date=body.hint.local_date,
                offering_key=body.hint.offering_key,
                action=ThirdPartyConsentAction(body.action),
                desired_local_date=body.desired.local_date if body.desired else None,
                desired_local_time=body.desired.local_time if body.desired else None,
                requester_display_name=body.requester_display_name,
                reason=body.reason,
                expires_in_minutes=body.expires_in_minutes,
                idempotency_key=idempotency_key,
            ),
        )
        return ConsentAcceptedView()

    async def list_mine(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
        inbound_contact: InboundContactHeader = None,
        status_filter: Annotated[Literal["pending"], Query(alias="status")] = "pending",
    ) -> tuple[PendingConsentView, ...]:
        require_capability(actor, "requests.read_third_party_consent")
        holder = admit_inbound_contact(inbound_contact, actor)
        if holder is None:
            raise _sender_required()
        response.headers["Cache-Control"] = "no-store"
        items = await commands.list_pending_for_holder(actor.organization_id, holder)
        return tuple(PendingConsentView.from_contract(item) for item in items)

    add_capability_route(
        router,
        "/by-holder-contact",
        request_by_holder_contact,
        capability="requests.request_third_party_consent",
        methods=["POST"],
        operation_id="third_party_consent_request_by_holder_contact",
        summary="Ask the holder found by number and day, without revealing anything",
        description=(
            "Requires X-RE-Inbound-Contact (the third party). When exactly one upcoming "
            "appointment of the current possessor of holder_contact falls on hint.local_date "
            "(and hint.offering_key), a consent request is created and the holder is asked. "
            "The response is always 202 accepted for a well-formed request, whether or not "
            "anything matched. A reschedule to desired is resolved when the holder accepts."
        ),
        status_code=status.HTTP_202_ACCEPTED,
        response_model=ConsentAcceptedView,
        responses={
            400: {"model": ErrorEnvelope, "description": "Sender attestation missing"},
            422: {"model": ErrorEnvelope, "description": "Invalid input"},
        },
    )
    add_capability_route(
        router,
        "/mine",
        list_mine,
        capability="requests.read_third_party_consent",
        methods=["GET"],
        operation_id="third_party_consent_list_mine",
        summary="Pending consent requests for the attested holder",
        description=(
            "Requires X-RE-Inbound-Contact of the holder (own, currently possessed number). "
            "Returns pending, unexpired requests to present in the holder's own chat."
        ),
        response_model=tuple[PendingConsentView, ...],
        responses={400: {"model": ErrorEnvelope, "description": "Sender attestation missing"}},
    )
