"""``appointments_change_visit_kind``: «esta cita es de un visitador» (or of a patient).

HUMAN staff, or the business agent under a staff member's delegation. Same capability as
``appointments_change_subject``: staff correcting who the appointment is for.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.booking.api.dependencies import IdempotencyKey
from request_engine.modules.booking.api.models import ReservationView
from request_engine.modules.booking.api.subject_change_routes import CHANGE_SUBJECT_CAPABILITY
from request_engine.modules.booking.application.commands.change_reservation_visit_kind import (
    MAX_VISIT_KIND_CHANGE_REASON,
    ChangeReservationVisitKindCommand,
    ChangeReservationVisitKindHandler,
    change_reservation_visit_kind,
)
from request_engine.modules.booking.application.errors import HumanStaffRequired
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import require_capability


class ChangeVisitKindBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    visit_kind: Literal["patient", "medical_visitor"] = Field(
        description="The right kind: a patient or a visitador médico."
    )
    expected_revision: int = Field(gt=0)
    reason: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_VISIT_KIND_CHANGE_REASON,
        description="Internal note for the audit; never shown to the patient.",
    )


def add_visit_kind_change_routes(
    router: APIRouter,
    *,
    handler: ChangeReservationVisitKindHandler,
    authenticated_actor: Callable[[Request], Awaitable[ActorContext]],
) -> None:
    async def change_visit_kind(
        reservation_id: UUID,
        body: ChangeVisitKindBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> ReservationView:
        require_capability(actor, CHANGE_SUBJECT_CAPABILITY)
        # HUMAN staff, or the business AGENT under the delegation of a staff member who
        # holds the capability (the audit names both). Never the agent's own authority.
        if not actor.acts_as_human_staff:
            raise HumanStaffRequired(actor.principal_id)
        reservation = await change_reservation_visit_kind(
            handler,
            ChangeReservationVisitKindCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                reservation_id=reservation_id,
                visit_kind=body.visit_kind,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
                reason=body.reason.strip() if body.reason is not None else None,
            ),
        )
        return ReservationView.from_contract(reservation)

    add_capability_route(
        router,
        "/{reservation_id}/visit-kind",
        change_visit_kind,
        capability=CHANGE_SUBJECT_CAPABILITY,
        methods=["POST"],
        operation_id="appointments_change_visit_kind",
        summary="Correct whether an appointment is for a patient or a visitador médico",
        description=(
            "Booked as a patient by mistake (or the other way round): staff fix the mark "
            "instead of cancelling and booking again. HUMAN staff only, or the business agent "
            "under a staff member's delegation (X-RE-Delegation-ID); 403 human_staff_required "
            "for an agent on its own authority. Capability appointments.change_subject. Keeps "
            "time, Resources, service, Location, patient and booked-by; requires the "
            "Reservation's current revision and bumps it. Only before arrival: the queue "
            "decides a visitor turn's priority once, at check-in, so after check-in (or with a "
            "live queue entry) the desk moves the turn instead (queue_entry_set_priority). "
            "Errors: 409 reservation_not_changeable (details.reason: same_kind, "
            "not_confirmed, started, already_served, checked_in, in_queue), 409 "
            "revision_conflict, 404 reservation_not_found."
        ),
        response_model=ReservationView,
        responses={
            403: {"model": ErrorEnvelope, "description": "Not human staff / no capability"},
            404: {"model": ErrorEnvelope, "description": "Reservation not found"},
            409: {"model": ErrorEnvelope, "description": "Not changeable or revision moved"},
        },
    )
