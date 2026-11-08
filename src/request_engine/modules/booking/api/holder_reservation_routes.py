"""What a holder's secretary sees for the attested sender.

* `appointments_list_mine` (E1): upcoming confirmed appointments;
* `appointments_overview_mine`: the same upcoming list plus the last attended visit per
  service, so the assistant can answer "when was my last check-up" and offer a
  follow-up. Same sender scope, capability and attestation rule as list_mine.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel

from request_engine.modules.booking.application.queries.holder_reservations import (
    MAX_HOLDER_LIMIT,
    MAX_HOLDER_WINDOW,
    HolderLastVisit,
    HolderReservation,
    HolderReservationReader,
    ListHolderReservationsQuery,
    list_holder_reservations,
    read_holder_overview,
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


class HolderVisitedOfferingView(BaseModel):
    offering_id: UUID
    offering_version_id: UUID
    offering_key: str
    display_name: str


class HolderLastVisitView(BaseModel):
    reservation_id: UUID
    visited_at: datetime
    offering: HolderVisitedOfferingView
    subject_party_id: UUID
    subject_display_name: str
    location_id: UUID | None
    authority_mode: str

    @classmethod
    def from_contract(cls, item: HolderLastVisit) -> "HolderLastVisitView":
        return cls(
            reservation_id=item.reservation_id,
            visited_at=item.visited_at,
            offering=HolderVisitedOfferingView(
                offering_id=item.offering_id,
                offering_version_id=item.offering_version_id,
                offering_key=item.offering_key,
                display_name=item.offering_display_name,
            ),
            subject_party_id=item.subject_party_id,
            subject_display_name=item.subject_display_name,
            location_id=item.location_id,
            authority_mode=item.authority_mode,
        )


class HolderOverviewView(BaseModel):
    upcoming: tuple[HolderReservationView, ...]
    last_visits: tuple[HolderLastVisitView, ...]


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
        query = _holder_query(actor, inbound_contact, window_start, window_end, limit)
        try:
            items = await list_holder_reservations(reader, query)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from None
        response.headers["Cache-Control"] = "no-store"
        return tuple(HolderReservationView.from_contract(item) for item in items)

    async def overview_mine(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
        inbound_contact: InboundContactHeader = None,
        window_start: datetime | None = None,
        window_end: datetime | None = None,
        limit: Annotated[int, Query(ge=1, le=MAX_HOLDER_LIMIT)] = 20,
    ) -> HolderOverviewView:
        require_capability(actor, "appointments.read_own")
        query = _holder_query(actor, inbound_contact, window_start, window_end, limit)
        try:
            overview = await read_holder_overview(reader, query)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from None
        response.headers["Cache-Control"] = "no-store"
        return HolderOverviewView(
            upcoming=tuple(HolderReservationView.from_contract(i) for i in overview.upcoming),
            last_visits=tuple(HolderLastVisitView.from_contract(i) for i in overview.last_visits),
        )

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
    add_capability_route(
        router,
        "/mine/overview",
        overview_mine,
        capability="appointments.read_own",
        methods=["GET"],
        operation_id="appointments_overview_mine",
        summary="Upcoming appointments and last visit per service for the attested sender",
        description=(
            "Requires X-RE-Inbound-Contact. `upcoming` is exactly appointments_list_mine "
            "(same window and limit rules). `last_visits` holds, for each subject and "
            "service the sender may see (holder_contact, party_representation or "
            "booked_by), the most recent attended visit: check-in time, else completion "
            "of the served visit; newest first, at most `limit` entries."
        ),
        response_model=HolderOverviewView,
        responses={400: {"model": ErrorEnvelope, "description": "Sender attestation missing"}},
    )


def _holder_query(
    actor: ActorContext,
    inbound_contact: str | None,
    window_start: datetime | None,
    window_end: datetime | None,
    limit: int,
) -> ListHolderReservationsQuery:
    sender = admit_inbound_contact(inbound_contact, actor)
    if sender is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="inbound_contact_required: send X-RE-Inbound-Contact for the sender",
        )
    start = window_start or datetime.now(UTC)
    return ListHolderReservationsQuery(
        organization_id=actor.organization_id,
        sender=sender,
        window_start=start,
        window_end=window_end or start + MAX_HOLDER_WINDOW,
        limit=limit,
    )
