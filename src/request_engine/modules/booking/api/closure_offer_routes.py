"""Closure offers (T4) HTTP: staff start/progress/call list, the patient's answer."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.booking.api.dependencies import IdempotencyKey
from request_engine.modules.booking.api.models import ReservationView
from request_engine.modules.booking.application.authority import SUBJECT_OVERRIDE_PERMISSION
from request_engine.modules.booking.application.closure_offers import (
    DEFAULT_HOLD_HOURS,
    AnswerClosureOfferCommand,
    ClosureOfferCommands,
    ClosureOfferItem,
    ClosureOfferReader,
    ClosureOfferRun,
    ClosureOfferSlot,
    PatientClosureOffer,
    ResolveClosureOfferCommand,
    StartClosureOffersCommand,
    StopClosureOffersCommand,
)
from request_engine.modules.booking.application.errors import HumanStaffRequired
from request_engine.modules.catalog.contracts.patient_reasons import PatientReasonCode
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    admit_inbound_contact,
)

START = "appointments.closure_offers_start"
READ = "appointments.closure_offers_read"
MANAGE = "appointments.closure_offers_manage"


class StartClosureOffersBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    closure_kind: Literal["location_closed", "resource_unavailable"]
    closure_id: UUID = Field(
        description="The Location hours exception or Resource schedule exception (unavailable)."
    )
    authority_party_id: UUID | None = Field(
        default=None,
        description="Required for an agent: the business Party it represents (owner's bot).",
    )
    hold_hours: int = Field(default=DEFAULT_HOLD_HOURS, ge=1, le=72)
    answer_minutes: int | None = Field(
        default=None,
        ge=30,
        le=480,
        description="Answer window before the staff call list; default 3 h, 1 h when the "
        "closure starts within 36 h of the notice.",
    )
    patient_reason: PatientReasonCode | None = None


class ClosureOfferSlotView(BaseModel):
    slot: int
    start_at: datetime
    end_at: datetime
    status: str

    @classmethod
    def from_contract(cls, value: ClosureOfferSlot) -> "ClosureOfferSlotView":
        return cls(
            slot=value.slot, start_at=value.start_at, end_at=value.end_at, status=value.status
        )


class ClosureOfferCountsView(BaseModel):
    total: int
    queued: int
    sent: int
    delivered: int
    answered: int
    moved: int
    declined: int
    call_list: int
    resolved: int
    skipped: int


class ClosureOfferRunView(BaseModel):
    id: UUID
    revision: int
    closure_kind: str
    closure_id: UUID
    location_id: UUID | None
    resource_id: UUID | None
    closure_start_at: datetime
    closure_end_at: datetime
    patient_reason: str | None
    hold_hours: int
    answer_minutes: int | None
    status: str
    stop_reason: str | None
    triggered_by_principal_id: UUID
    created_at: datetime
    next_send_at: datetime | None
    counts: ClosureOfferCountsView

    @classmethod
    def from_contract(cls, run: ClosureOfferRun) -> "ClosureOfferRunView":
        return cls(
            id=run.id,
            revision=run.revision,
            closure_kind=run.closure_kind,
            closure_id=run.closure_id,
            location_id=run.location_id,
            resource_id=run.resource_id,
            closure_start_at=run.closure_start_at,
            closure_end_at=run.closure_end_at,
            patient_reason=run.patient_reason,
            hold_hours=run.hold_hours,
            answer_minutes=run.answer_minutes,
            status=run.status,
            stop_reason=run.stop_reason,
            triggered_by_principal_id=run.triggered_by_principal_id,
            created_at=run.created_at,
            next_send_at=run.next_send_at,
            counts=ClosureOfferCountsView(
                total=run.counts.total,
                queued=run.counts.queued,
                sent=run.counts.sent,
                delivered=run.counts.delivered,
                answered=run.counts.answered,
                moved=run.counts.moved,
                declined=run.counts.declined,
                call_list=run.counts.call_list,
                resolved=run.counts.resolved,
                skipped=run.counts.skipped,
            ),
        )


class ClosureOfferItemView(BaseModel):
    id: UUID
    revision: int
    run_id: UUID
    reservation_id: UUID
    subject_party_id: UUID
    subject_display_name: str
    contact_value: str | None
    original_start_at: datetime
    status: str
    call_reason: str | None
    send_at: datetime
    offered_at: datetime | None
    answer_due_at: datetime | None
    holds_expire_at: datetime | None
    delivered_at: datetime | None
    delivery_failed_at: datetime | None
    answered_at: datetime | None
    moved_to_start_at: datetime | None
    resolution: str | None
    resolution_note: str | None
    resolved_at: datetime | None
    notice_task_id: UUID | None
    slots: tuple[ClosureOfferSlotView, ...]

    @classmethod
    def from_contract(cls, item: ClosureOfferItem) -> "ClosureOfferItemView":
        data = {key: getattr(item, key) for key in cls.model_fields if key != "slots"}
        return cls(**data, slots=tuple(ClosureOfferSlotView.from_contract(s) for s in item.slots))


class ClosureOfferRunDetailView(BaseModel):
    run: ClosureOfferRunView
    items: tuple[ClosureOfferItemView, ...]


class PatientClosureOfferView(BaseModel):
    item_id: UUID
    reservation_id: UUID
    status: str
    closure_start_at: datetime
    closure_end_at: datetime
    patient_reason: str | None
    answer_due_at: datetime | None
    holds_expire_at: datetime | None
    slots: tuple[ClosureOfferSlotView, ...]

    @classmethod
    def from_contract(cls, offer: PatientClosureOffer) -> "PatientClosureOfferView":
        return cls(
            item_id=offer.item_id,
            reservation_id=offer.reservation_id,
            status=offer.status,
            closure_start_at=offer.closure_start_at,
            closure_end_at=offer.closure_end_at,
            patient_reason=offer.patient_reason,
            answer_due_at=offer.answer_due_at,
            holds_expire_at=offer.holds_expire_at,
            slots=tuple(ClosureOfferSlotView.from_contract(s) for s in offer.slots),
        )


class AcceptClosureOfferBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slot: int = Field(ge=1, le=3, description="Which held time (1..3), as offered.")
    expected_revision: int = Field(gt=0)


class DeclineClosureOfferBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(gt=0)


class ClosureOfferDeclinedView(BaseModel):
    reservation_id: UUID
    status: Literal["declined"] = "declined"


class ResolveClosureOfferBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(gt=0)
    resolution: Literal["rescheduled", "cancelled", "unreachable", "kept", "other"]
    note: str | None = Field(default=None, min_length=1, max_length=250)


def _require_human(actor: ActorContext, capability: str) -> None:
    require_capability(actor, capability)
    # HUMAN staff, or the business AGENT under that staff member's delegation.
    if not actor.acts_as_human_staff:
        raise HumanStaffRequired(actor.principal_id)


_ERRORS = {
    403: {"model": ErrorEnvelope, "description": "Capability / authority missing"},
    404: {"model": ErrorEnvelope, "description": "Not found"},
    409: {"model": ErrorEnvelope, "description": "State or revision conflict"},
}


def add_closure_offer_routes(  # noqa: C901 - one cohesive route table
    router: APIRouter,
    *,
    commands: ClosureOfferCommands,
    reader: ClosureOfferReader,
    authenticated_actor: Callable[[Request], Awaitable[ActorContext]],
) -> None:
    async def start(
        body: StartClosureOffersBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        response: Response,
    ) -> ClosureOfferRunView:
        require_capability(actor, START)
        # A delegated AGENT acts as the delegating staff member (operator mode).
        is_agent = not actor.acts_as_human_staff
        if is_agent and body.authority_party_id is None:
            raise HumanStaffRequired(actor.principal_id)
        run, created = await commands.start(
            StartClosureOffersCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                idempotency_key=idempotency_key,
                closure_kind=body.closure_kind,
                closure_id=body.closure_id,
                authority_party_id=body.authority_party_id,
                is_agent=is_agent,
                hold_hours=body.hold_hours,
                answer_minutes=body.answer_minutes,
                patient_reason=body.patient_reason,
            )
        )
        response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return ClosureOfferRunView.from_contract(run)

    async def list_runs(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
    ) -> tuple[ClosureOfferRunView, ...]:
        require_capability(actor, READ)
        runs = await reader.list_runs(actor.organization_id, limit=limit)
        return tuple(ClosureOfferRunView.from_contract(run) for run in runs)

    async def read_run(
        run_id: UUID, actor: Annotated[ActorContext, Depends(authenticated_actor)]
    ) -> ClosureOfferRunDetailView:
        require_capability(actor, READ)
        run, items = await reader.read_run(actor.organization_id, run_id)
        return ClosureOfferRunDetailView(
            run=ClosureOfferRunView.from_contract(run),
            items=tuple(ClosureOfferItemView.from_contract(item) for item in items),
        )

    async def stop(
        run_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> ClosureOfferRunView:
        _require_human(actor, MANAGE)
        run = await commands.stop(
            StopClosureOffersCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                run_id=run_id,
                idempotency_key=idempotency_key,
            )
        )
        return ClosureOfferRunView.from_contract(run)

    async def resolve(
        item_id: UUID,
        body: ResolveClosureOfferBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> ClosureOfferItemView:
        _require_human(actor, MANAGE)
        item = await commands.resolve(
            ResolveClosureOfferCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                item_id=item_id,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
                resolution=body.resolution,
                note=body.note.strip() if body.note else None,
            )
        )
        return ClosureOfferItemView.from_contract(item)

    async def patient_offer(
        reservation_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        inbound_contact: InboundContactHeader = None,
    ) -> PatientClosureOfferView:
        require_capability(actor, "appointments.read")
        offer = await reader.patient_offer(
            actor.organization_id,
            principal_id=actor.principal_id,
            reservation_id=reservation_id,
            allow_subject_override=actor.allows(SUBJECT_OVERRIDE_PERMISSION),
            inbound_contact=admit_inbound_contact(inbound_contact, actor),
        )
        return PatientClosureOfferView.from_contract(offer)

    async def accept(
        reservation_id: UUID,
        body: AcceptClosureOfferBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> ReservationView:
        require_capability(actor, "appointments.reschedule")
        reservation = await commands.answer(
            AnswerClosureOfferCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                reservation_id=reservation_id,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
                slot=body.slot,
                allow_subject_override=actor.allows(SUBJECT_OVERRIDE_PERMISSION),
                inbound_contact=admit_inbound_contact(inbound_contact, actor),
            )
        )
        assert reservation is not None
        return ReservationView.from_contract(reservation)

    async def decline(
        reservation_id: UUID,
        body: DeclineClosureOfferBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> ClosureOfferDeclinedView:
        require_capability(actor, "appointments.reschedule")
        await commands.answer(
            AnswerClosureOfferCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                reservation_id=reservation_id,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
                slot=None,
                allow_subject_override=actor.allows(SUBJECT_OVERRIDE_PERMISSION),
                inbound_contact=admit_inbound_contact(inbound_contact, actor),
            )
        )
        return ClosureOfferDeclinedView(reservation_id=reservation_id)

    add_capability_route(
        router,
        "/closure-offers",
        start,
        capability=START,
        methods=["POST"],
        operation_id="appointments_closure_offers_start",
        summary="Offer held alternative times to every patient of a closed day",
        description=(
            "After a closed day (Location hours exception) or a provider block (Resource "
            "schedule exception), queue one paced offer per affected confirmed appointment, "
            "nearest first (60-120 s apart, about 30-60 per hour). Each send holds up to 3 "
            "alternative times (CapacityHolds, released hold_hours after the offer, moved "
            "past the night and the first morning hours so the patient gets waking hours) "
            "and notifies the patient; no answer within the answer window puts the patient "
            "on the staff call list. One run per closure: a second call answers the same run "
            "(200). HUMAN staff, or an agent acting for the business Party (authority_party_id)."
        ),
        response_model=ClosureOfferRunView,
        status_code=status.HTTP_201_CREATED,
        responses=_ERRORS,
    )
    add_capability_route(
        router,
        "/closure-offers",
        list_runs,
        capability=READ,
        methods=["GET"],
        operation_id="appointments_closure_offers_list",
        summary="Recent closure offer runs with their progress",
        response_model=tuple[ClosureOfferRunView, ...],
    )
    add_capability_route(
        router,
        "/closure-offers/{run_id}",
        read_run,
        capability=READ,
        methods=["GET"],
        operation_id="appointments_closure_offers_read",
        summary="One closure offer run: progress, every patient and the call list",
        response_model=ClosureOfferRunDetailView,
        responses=_ERRORS,
    )
    add_capability_route(
        router,
        "/closure-offers/{run_id}/stop",
        stop,
        capability=MANAGE,
        methods=["POST"],
        operation_id="appointments_closure_offers_stop",
        summary="Stop sending; the patients not yet notified go to the call list",
        description=(
            "HUMAN staff (or the agent under their delegation). Sending also stops by "
            "itself on a WhatsApp warning."
        ),
        response_model=ClosureOfferRunView,
        responses=_ERRORS,
    )
    add_capability_route(
        router,
        "/closure-offers/items/{item_id}/resolve",
        resolve,
        capability=MANAGE,
        methods=["POST"],
        operation_id="appointments_closure_offer_resolve",
        summary="Record that staff handled a patient of the call list",
        description=(
            "HUMAN staff (or the agent under their delegation). Releases the patient's held times."
        ),
        response_model=ClosureOfferItemView,
        responses=_ERRORS,
    )
    add_capability_route(
        router,
        "/{reservation_id}/closure-offer",
        patient_offer,
        capability="appointments.read",
        methods=["GET"],
        operation_id="appointments_closure_offer_read",
        summary="The held alternative times offered for this appointment",
        description=(
            "Same authority as appointments_read (X-RE-Inbound-Contact for the patient's "
            "assistant). 404 closure_offer_not_found when there is none."
        ),
        response_model=PatientClosureOfferView,
        responses=_ERRORS,
    )
    add_capability_route(
        router,
        "/{reservation_id}/closure-offer/accept",
        accept,
        capability="appointments.reschedule",
        methods=["POST"],
        operation_id="appointments_closure_offer_accept",
        summary="Move the appointment into one of its held alternative times",
        description=(
            "A reschedule into the held time (same authority and revision rules as "
            "appointments_reschedule; the hold guarantees the time). Errors: 404 "
            "closure_offer_not_found, 409 closure_offer_slot_unavailable (expired, taken or "
            "stale: search another time), 409 revision_conflict."
        ),
        response_model=ReservationView,
        responses=_ERRORS,
    )
    add_capability_route(
        router,
        "/{reservation_id}/closure-offer/decline",
        decline,
        capability="appointments.reschedule",
        methods=["POST"],
        operation_id="appointments_closure_offer_decline",
        summary="None of the held times suits the patient: release them",
        response_model=ClosureOfferDeclinedView,
        responses=_ERRORS,
    )
