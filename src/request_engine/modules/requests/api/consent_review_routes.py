"""Staff follow-up of unanswered third-party requests (HUMAN staff only).

Owner decision 2026-11-10: a third-party request the holder never answers expires at
min(24 h, the appointment start) and goes to staff, who decide by phone or in person and
leave a note. Holding the capability is necessary but not sufficient: an AGENT or
INTEGRATION principal is refused (``consent_staff_only``), so the patient-facing
assistant never lists who asked whom about which appointment.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.requests.api.router import IdempotencyKey
from request_engine.modules.requests.application.commands.third_party_consent_review import (
    MAX_REVIEW_NOTE,
    MAX_UNANSWERED_LIMIT,
    ListUnansweredConsentsQuery,
    ReviewUnansweredConsentCommand,
    ThirdPartyConsentReview,
    list_unanswered_consents,
    review_unanswered_consent,
)
from request_engine.modules.requests.application.errors import ConsentStaffOnly
from request_engine.modules.requests.contracts.third_party_consent import (
    UnansweredThirdPartyConsent,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import ActorContext, PrincipalKind
from request_engine.platform.security.http import require_capability

_LIST = "requests.list_unanswered_third_party_consent"
_REVIEW = "requests.review_third_party_consent"


class ReviewUnansweredConsentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(gt=0)
    note: str = Field(min_length=1, max_length=MAX_REVIEW_NOTE)


class UnansweredAppointmentView(BaseModel):
    reservation_id: UUID
    start_at: datetime | None
    status: str | None
    offering_display_name: str | None


class DesiredLocalView(BaseModel):
    local_date: str
    local_time: str


class UnansweredConsentView(BaseModel):
    consent_request_id: UUID
    revision: int
    status: str
    action: str
    requester_display_name: str | None
    requester_contact: str | None
    holder_party_id: UUID
    holder_display_name: str
    appointment: UnansweredAppointmentView
    desired: DesiredLocalView | None
    proposed_start_at: datetime | None
    expires_at: datetime
    created_at: datetime
    staff_reviewed_at: datetime | None
    staff_review_note: str | None

    @classmethod
    def from_contract(cls, item: UnansweredThirdPartyConsent) -> "UnansweredConsentView":
        contact = (
            f"{item.requester_contact_channel}:{item.requester_contact_value}"
            if item.requester_contact_channel and item.requester_contact_value
            else None
        )
        desired = (
            DesiredLocalView(local_date=item.desired_local_date, local_time=item.desired_local_time)
            if item.desired_local_date and item.desired_local_time
            else None
        )
        return cls(
            consent_request_id=item.id,
            revision=item.revision,
            status="expired",
            action=item.action.value,
            requester_display_name=item.requester_display_name,
            requester_contact=contact,
            holder_party_id=item.holder_party_id,
            holder_display_name=item.holder_display_name,
            appointment=UnansweredAppointmentView(
                reservation_id=item.reservation_id,
                start_at=item.appointment_start_at,
                status=item.appointment_status,
                offering_display_name=item.offering_display_name,
            ),
            desired=desired,
            proposed_start_at=item.proposed_start_at,
            expires_at=item.expires_at,
            created_at=item.created_at,
            staff_reviewed_at=item.staff_reviewed_at,
            staff_review_note=item.staff_review_note,
        )


class UnansweredConsentListView(BaseModel):
    items: tuple[UnansweredConsentView, ...]


def _require_staff(actor: ActorContext, capability: str) -> None:
    require_capability(actor, capability)
    if actor.principal_kind is not PrincipalKind.HUMAN:
        raise ConsentStaffOnly(actor.principal_id)


def add_consent_review_routes(
    router: APIRouter,
    *,
    review: ThirdPartyConsentReview,
    authenticated_actor: Callable[[Request], Awaitable[ActorContext]],
) -> None:
    async def list_unanswered(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
        limit: Annotated[int, Query(ge=1, le=MAX_UNANSWERED_LIMIT)] = 50,
    ) -> UnansweredConsentListView:
        _require_staff(actor, _LIST)
        response.headers["Cache-Control"] = "no-store"
        items = await list_unanswered_consents(
            review, ListUnansweredConsentsQuery(organization_id=actor.organization_id, limit=limit)
        )
        return UnansweredConsentListView(
            items=tuple(UnansweredConsentView.from_contract(item) for item in items)
        )

    async def review_unanswered(
        consent_request_id: UUID,
        body: ReviewUnansweredConsentBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> UnansweredConsentView:
        _require_staff(actor, _REVIEW)
        item = await review_unanswered_consent(
            review,
            ReviewUnansweredConsentCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                consent_request_id=consent_request_id,
                expected_revision=body.expected_revision,
                note=body.note,
                idempotency_key=idempotency_key,
            ),
        )
        return UnansweredConsentView.from_contract(item)

    errors: dict[int | str, dict[str, object]] = {
        403: {"model": ErrorEnvelope, "description": "Capability missing or not human staff"},
        404: {"model": ErrorEnvelope, "description": "Consent request not found"},
        409: {"model": ErrorEnvelope, "description": "Not unanswered, or revision conflict"},
        422: {"model": ErrorEnvelope, "description": "Invalid input"},
    }
    add_capability_route(
        router,
        "/unanswered",
        list_unanswered,
        capability=_LIST,
        methods=["GET"],
        operation_id="third_party_consent_list_unanswered",
        summary="List third-party requests nobody answered",
        description=(
            "Requests the holder never answered (expired at min(requested window, the "
            "appointment start)), not yet followed up, most urgent appointment first, with "
            "who asked (name and attested number) so staff can call. HUMAN staff only."
        ),
        response_model=UnansweredConsentListView,
        responses={403: errors[403]},
    )
    add_capability_route(
        router,
        "/{consent_request_id}/staff-review",
        review_unanswered,
        capability=_REVIEW,
        methods=["POST"],
        operation_id="third_party_consent_staff_review",
        summary="Record the staff follow-up of an unanswered request",
        description=(
            "Marks an unanswered request as handled with a note (expiring it first when it "
            "is due). The appointment itself is changed with the normal staff commands."
        ),
        response_model=UnansweredConsentView,
        responses=errors,
    )
