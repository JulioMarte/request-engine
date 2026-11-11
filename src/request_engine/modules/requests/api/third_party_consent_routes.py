"""HTTP surface of the third-party consent envelope (Requests owner)."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.requests.api.consent_review_routes import add_consent_review_routes
from request_engine.modules.requests.api.holder_consent_routes import add_holder_consent_routes
from request_engine.modules.requests.api.router import IdempotencyKey
from request_engine.modules.requests.application.commands.third_party_consent import (
    MAX_CONSENT_MINUTES,
    MIN_CONSENT_MINUTES,
    RequestThirdPartyConsentCommand,
    RespondThirdPartyConsentCommand,
    ThirdPartyConsentCommands,
    request_third_party_consent,
    respond_third_party_consent,
)
from request_engine.modules.requests.application.commands.third_party_consent_review import (
    ThirdPartyConsentReview,
)
from request_engine.modules.requests.application.errors import (
    ConsentHolderProofRequired,
    ConsentRequestNotFound,
)
from request_engine.modules.requests.contracts.third_party_consent import (
    ThirdPartyConsentAction,
    ThirdPartyConsentRequest,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    admit_inbound_contact,
)


class RequestThirdPartyConsentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reservation_id: UUID
    expected_reservation_revision: int = Field(gt=0)
    action: Literal["cancel", "reschedule"]
    option_id: str | None = Field(default=None, min_length=1, max_length=4096)
    reason: str | None = Field(default=None, min_length=1, max_length=500)
    requester_display_name: str | None = Field(default=None, min_length=1, max_length=120)
    expires_in_minutes: int = Field(default=24 * 60, ge=MIN_CONSENT_MINUTES, le=MAX_CONSENT_MINUTES)


class RespondThirdPartyConsentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    response: Literal["accepted", "declined"]
    expected_revision: int = Field(gt=0)


class ThirdPartyConsentView(BaseModel):
    consent_request_id: UUID
    reservation_id: UUID
    holder_party_id: UUID
    requester_party_id: UUID | None
    requester_display_name: str | None
    action: str
    status: str
    expires_at: datetime
    revision: int
    created_at: datetime
    responded_at: datetime | None
    completed_at: datetime | None
    outcome_code: str | None
    outcome_reservation_revision: int | None

    @classmethod
    def from_contract(cls, consent: ThirdPartyConsentRequest) -> "ThirdPartyConsentView":
        return cls(
            consent_request_id=consent.id,
            reservation_id=consent.reservation_id,
            holder_party_id=consent.holder_party_id,
            requester_party_id=consent.requester_party_id,
            requester_display_name=consent.requester_display_name,
            action=consent.action.value,
            status=consent.status.value,
            expires_at=consent.expires_at,
            revision=consent.revision,
            created_at=consent.created_at,
            responded_at=consent.responded_at,
            completed_at=consent.completed_at,
            outcome_code=consent.outcome_code,
            outcome_reservation_revision=consent.outcome_reservation_revision,
        )


_ERRORS: dict[int | str, dict[str, object]] = {
    403: {"model": ErrorEnvelope, "description": "Capability or holder proof missing"},
    404: {"model": ErrorEnvelope, "description": "Reservation or consent request not found"},
    409: {"model": ErrorEnvelope, "description": "Lifecycle, revision or idempotency conflict"},
    422: {"model": ErrorEnvelope, "description": "Invalid input"},
}


def create_third_party_consent_router(
    *,
    commands: ThirdPartyConsentCommands,
    review: ThirdPartyConsentReview,
    actor_resolver: ActorResolver,
) -> APIRouter:
    router = APIRouter(prefix="/v1/third-party-consent-requests", tags=["requests"])

    async def authenticated_actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def request_consent(
        body: RequestThirdPartyConsentBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> ThirdPartyConsentView:
        require_capability(actor, "requests.request_third_party_consent")
        consent = await request_third_party_consent(
            commands,
            RequestThirdPartyConsentCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                reservation_id=body.reservation_id,
                expected_reservation_revision=body.expected_reservation_revision,
                action=ThirdPartyConsentAction(body.action),
                idempotency_key=idempotency_key,
                expires_in_minutes=body.expires_in_minutes,
                option_id=body.option_id,
                reason=body.reason,
                requester_display_name=(
                    body.requester_display_name.strip() if body.requester_display_name else None
                ),
                requester_contact=admit_inbound_contact(inbound_contact, actor),
            ),
        )
        return ThirdPartyConsentView.from_contract(consent)

    async def respond(
        consent_request_id: UUID,
        body: RespondThirdPartyConsentBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> ThirdPartyConsentView:
        require_capability(actor, "requests.respond_third_party_consent")
        holder_contact = admit_inbound_contact(inbound_contact, actor)
        if holder_contact is None:
            raise ConsentHolderProofRequired()
        consent = await respond_third_party_consent(
            commands,
            RespondThirdPartyConsentCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                consent_request_id=consent_request_id,
                expected_revision=body.expected_revision,
                accepted=body.response == "accepted",
                holder_contact=holder_contact,
                idempotency_key=idempotency_key,
            ),
        )
        return ThirdPartyConsentView.from_contract(consent)

    async def read(
        consent_request_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
    ) -> ThirdPartyConsentView:
        require_capability(actor, "requests.read_third_party_consent")
        response.headers["Cache-Control"] = "no-store"
        consent = await commands.read(actor.organization_id, consent_request_id)
        if consent is None:
            raise ConsentRequestNotFound("ThirdPartyConsentRequest", consent_request_id)
        return ThirdPartyConsentView.from_contract(consent)

    # Fixed paths before "/{consent_request_id}" so they are never parsed as an id.
    add_holder_consent_routes(router, commands=commands, authenticated_actor=authenticated_actor)
    add_consent_review_routes(router, review=review, authenticated_actor=authenticated_actor)
    add_capability_route(
        router,
        "",
        request_consent,
        capability="requests.request_third_party_consent",
        methods=["POST"],
        operation_id="third_party_consent_request",
        summary="Ask the holder to consent to a change a third party asked for",
        description=(
            "Records a cancel/reschedule a third party asked for and sends the holder a "
            "third_party_consent message on the holder's possession-verified WhatsApp. "
            "Nothing changes on the appointment until the holder accepts."
        ),
        status_code=status.HTTP_201_CREATED,
        response_model=ThirdPartyConsentView,
        responses=_ERRORS,
    )
    add_capability_route(
        router,
        "/{consent_request_id}/respond",
        respond,
        capability="requests.respond_third_party_consent",
        methods=["POST"],
        operation_id="third_party_consent_respond",
        summary="Record the holder's answer",
        description=(
            "Requires X-RE-Inbound-Contact attesting the holder's own possession-verified "
            "contact point. An acceptance executes the change with the holder's authority."
        ),
        response_model=ThirdPartyConsentView,
        responses=_ERRORS,
    )
    add_capability_route(
        router,
        "/{consent_request_id}",
        read,
        capability="requests.read_third_party_consent",
        methods=["GET"],
        operation_id="third_party_consent_read",
        response_model=ThirdPartyConsentView,
        responses={404: _ERRORS[404]},
    )
    return router
