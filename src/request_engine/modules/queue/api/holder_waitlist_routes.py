"""`waitlist_list_mine`: the attested holder's waitlist entries and open offers (E9)."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel

from request_engine.modules.queue.application.queries.holder_waitlist import (
    HolderWaitlistEntry,
    HolderWaitlistReader,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    admit_inbound_contact,
)


class HolderSlotOfferView(BaseModel):
    slot_offer_id: UUID
    expected_revision: int
    expires_at: datetime
    start_at: datetime
    end_at: datetime
    location_id: UUID | None


class HolderWaitlistEntryView(BaseModel):
    waitlist_entry_id: UUID
    expected_revision: int
    status: str
    offering_id: UUID
    offering_key: str
    offering_display_name: str
    subject_party_id: UUID
    subject_display_name: str
    location_id: UUID | None
    earliest_start: datetime | None
    latest_start: datetime | None
    offers: tuple[HolderSlotOfferView, ...]

    @classmethod
    def from_contract(cls, item: HolderWaitlistEntry) -> "HolderWaitlistEntryView":
        return cls(
            waitlist_entry_id=item.waitlist_entry_id,
            expected_revision=item.revision,
            status=item.status,
            offering_id=item.offering_id,
            offering_key=item.offering_key,
            offering_display_name=item.offering_display_name,
            subject_party_id=item.subject_party_id,
            subject_display_name=item.subject_display_name,
            location_id=item.location_id,
            earliest_start=item.earliest_start,
            latest_start=item.latest_start,
            offers=tuple(
                HolderSlotOfferView(
                    slot_offer_id=offer.slot_offer_id,
                    expected_revision=offer.revision,
                    expires_at=offer.expires_at,
                    start_at=offer.start_at,
                    end_at=offer.end_at,
                    location_id=offer.location_id,
                )
                for offer in item.offers
            ),
        )


def add_holder_waitlist_routes(
    router: APIRouter,
    *,
    reader: HolderWaitlistReader,
    authenticated_actor: Callable[[Request], Awaitable[ActorContext]],
) -> None:
    async def list_mine(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
        inbound_contact: InboundContactHeader = None,
    ) -> tuple[HolderWaitlistEntryView, ...]:
        require_capability(actor, "waitlist.read_own")
        sender = admit_inbound_contact(inbound_contact, actor)
        if sender is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="inbound_contact_required: send X-RE-Inbound-Contact for the sender",
            )
        response.headers["Cache-Control"] = "no-store"
        entries = await reader.list_holder_waitlist(actor.organization_id, sender)
        return tuple(HolderWaitlistEntryView.from_contract(item) for item in entries)

    add_capability_route(
        router,
        "/waitlist/mine",
        list_mine,
        capability="waitlist.read_own",
        methods=["GET"],
        operation_id="waitlist_list_mine",
        summary="The attested holder's waitlist entries and open offers",
        description=(
            "Requires X-RE-Inbound-Contact. Active entries (at most 50, oldest first) of the "
            "Party that currently possesses the sender's own number, each with its open, "
            "unexpired slot offers; use expected_revision with waitlist_leave, "
            "waitlist_accept_offer or waitlist_decline_offer."
        ),
        response_model=tuple[HolderWaitlistEntryView, ...],
        responses={400: {"model": ErrorEnvelope, "description": "Sender attestation missing"}},
    )
