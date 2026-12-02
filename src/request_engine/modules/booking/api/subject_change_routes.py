"""``appointments_change_subject``: «esta cita es de otra persona».

HUMAN staff, or the business agent under a staff member's delegation.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.booking.api.dependencies import IdempotencyKey
from request_engine.modules.booking.api.models import ReservationView
from request_engine.modules.booking.application.commands.change_reservation_subject import (
    MAX_SUBJECT_CHANGE_REASON,
    ChangeReservationSubjectCommand,
    ChangeReservationSubjectHandler,
    change_reservation_subject,
)
from request_engine.modules.booking.application.errors import HumanStaffRequired
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import require_capability

CHANGE_SUBJECT_CAPABILITY = "appointments.change_subject"


class ChangeSubjectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject_party_id: UUID
    expected_revision: int = Field(gt=0)
    reason: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_SUBJECT_CHANGE_REASON,
        description="Internal note for the audit; never shown to the patient.",
    )


def add_subject_change_routes(
    router: APIRouter,
    *,
    handler: ChangeReservationSubjectHandler,
    authenticated_actor: Callable[[Request], Awaitable[ActorContext]],
) -> None:
    async def change_subject(
        reservation_id: UUID,
        body: ChangeSubjectBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> ReservationView:
        require_capability(actor, CHANGE_SUBJECT_CAPABILITY)
        # HUMAN staff, or the business AGENT under the delegation of a staff member who
        # holds the capability (the audit names both). Never the agent's own authority.
        if not actor.acts_as_human_staff:
            raise HumanStaffRequired(actor.principal_id)
        reservation = await change_reservation_subject(
            handler,
            ChangeReservationSubjectCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                reservation_id=reservation_id,
                subject_party_id=body.subject_party_id,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
                reason=body.reason.strip() if body.reason is not None else None,
            ),
        )
        return ReservationView.from_contract(reservation)

    add_capability_route(
        router,
        "/{reservation_id}/change-subject",
        change_subject,
        capability=CHANGE_SUBJECT_CAPABILITY,
        methods=["POST"],
        operation_id="appointments_change_subject",
        summary="Move an appointment to the right patient",
        description=(
            "«Esta cita es de otra persona». HUMAN staff only, or the business agent under a "
            "staff member's delegation (X-RE-Delegation-ID); 403 human_staff_required for an "
            "agent on its own authority. Keeps time, Resources, service and Location; requires the "
            "Reservation's current revision. The old patient's attendance answer stops "
            "counting, pending reminders follow the new patient, booked-by provenance is "
            "kept and authority is recomputed against the new patient. Errors: 404 "
            "party_not_found, 409 reservation_not_changeable (details.reason: "
            "not_confirmed, started, already_served, checked_in, in_queue, same_subject), "
            "409 revision_conflict."
        ),
        response_model=ReservationView,
        responses={
            403: {"model": ErrorEnvelope, "description": "Not human staff / no capability"},
            404: {"model": ErrorEnvelope, "description": "Reservation or Party not found"},
            409: {"model": ErrorEnvelope, "description": "Not changeable or revision moved"},
        },
    )
