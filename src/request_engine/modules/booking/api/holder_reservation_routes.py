"""`appointments_list_mine`: what a holder's secretary sees for the attested sender (E1)."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel

from request_engine.modules.booking.application.queries.holder_reservations import (
    MAX_HOLDER_LIMIT,
    MAX_HOLDER_WINDOW,
    HolderReservation,
    HolderReservationReader,
    ListHolderReservationsQuery,
    list_holder_reservations,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    admit_inbound_contact,
)


class HolderOfferingView(BaseModel):
    offering_version_id: UUID
    offering_key: str
    display_name: str


class HolderReservationView(BaseModel):
    id: UUID
    revision: int
    status: str
    start_at: datetime
    end_at: datetime
    offering: HolderOfferingView
    subject_party_id: UUID
    subject_display_name: str
    location_id: UUID | None
    authority_mode: str

    @classmethod
    def from_contract(cls, item: HolderReservation) -> "HolderReservationView":
        return cls(
            id=item.reservation_id,
            revision=item.revision,
            status=item.status,
            start_at=item.start_at,
            end_at=item.end_at,
            offering=HolderOfferingView(
                offering_version_id=item.offering_version_id,
                offering_key=item.offering_key,
                display_name=item.offering_display_name,
            ),
            subject_party_id=item.subject_party_id,
            subject_display_name=item.subject_display_name,
            location_id=item.location_id,
            authority_mode=item.authority_mode,
        )


def add_holder_reservation_routes(
    router: APIRouter,
    *,
    reader: HolderReservationReader,
    authenticated_actor: Callable[[Request], Awaitable[ActorContext]],
) -> None:
    async def list_mine(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
        inbound_contact: InboundContactHeader = None,
        window_start: datetime | None = None,
        window_end: datetime | None = None,
        limit: Annotated[int, Query(ge=1, le=MAX_HOLDER_LIMIT)] = 20,
    ) -> tuple[HolderReservationView, ...]:
        require_capability(actor, "appointments.read_own")
        sender = admit_inbound_contact(inbound_contact, actor)
        if sender is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="inbound_contact_required: send X-RE-Inbound-Contact for the sender",
            )
        start = window_start or datetime.now(UTC)
        end = window_end or start + MAX_HOLDER_WINDOW
        try:
            items = await list_holder_reservations(
                reader,
                ListHolderReservationsQuery(
                    organization_id=actor.organization_id,
                    sender=sender,
                    window_start=start,
                    window_end=end,
                    limit=limit,
                ),
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from None
        response.headers["Cache-Control"] = "no-store"
        return tuple(HolderReservationView.from_contract(item) for item in items)

    add_capability_route(
        router,
        "/mine",
        list_mine,
        capability="appointments.read_own",
        methods=["GET"],
        operation_id="appointments_list_mine",
        summary="List the attested sender's upcoming appointments",
        description=(
            "Requires X-RE-Inbound-Contact. Returns confirmed appointments, earliest first "
            "(window at most 182 days, default from now; limit at most 50), where the sender "
            "is the holder (holder_contact), represents the subject (party_representation) "
            "or booked it from the same number (booked_by)."
        ),
        response_model=tuple[HolderReservationView, ...],
        responses={400: {"model": ErrorEnvelope, "description": "Sender attestation missing"}},
    )
