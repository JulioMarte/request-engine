"""Client turn operations (design ``fila`` Q1/Q2) and the queue's turn policy.

* ``queue_ticket_status`` - GET /v1/queue-entries/{id}/ticket (``queue.status``)
* ``queue_tickets_list_mine`` - GET /v1/queue-tickets/mine (``queue.read_own``; requires
  ``X-RE-Inbound-Contact``)
* ``queue_ticket_arrive`` - POST /v1/queue-entries/{id}/arrive (``queue.arrive``)
* ``queue_service_policy_read`` / ``queue_service_policy_update`` -
  GET/PUT /v1/queues/{id}/policy (``queue.read_configuration`` / ``queue.configure_policy``)

The estimate is advisory: a range computed by the engine (never by a model), with
``state = unknown`` when there is nothing honest to say beyond «N ahead».
"""

from collections.abc import Awaitable, Callable
from datetime import date, datetime, time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.queue.api.models import QueueEntryView
from request_engine.modules.queue.application.commands.arrive_turn import (
    ArriveTurnCommand,
    ArriveTurnExecutor,
    arrive_turn,
)
from request_engine.modules.queue.application.commands.configure_turn_policy import (
    TurnPolicyExecutor,
    UpdateTurnPolicyCommand,
)
from request_engine.modules.queue.application.queries.turn_tickets import TurnTicketReader
from request_engine.modules.queue.contracts.turns import QueueTicket
from request_engine.modules.queue.domain.turn_policy import (
    DEFAULT_DAY_BEFORE_NOTICE_AT,
    MAX_ADVANCE_DAYS,
    MissedTurn,
    QueueTurnPolicy,
    StoredTurnPolicy,
    TurnOrdering,
    VisitorSlot,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    admit_inbound_contact,
)

SUBJECT_OVERRIDE_PERMISSION = "queue.subject_override"

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=250)]


class TurnsAheadView(BaseModel):
    total: int
    on_site: int = Field(description="Present in the waiting room.")
    remote: int = Field(description="Holding a turn from outside; some will not come.")


class TurnEstimateView(BaseModel):
    state: Literal["known", "cold_start", "doctor_not_started", "unknown"]
    earliest_at: datetime | None
    likely_at: datetime | None
    latest_at: datetime | None
    recommended_arrival_at: datetime | None
    basis: str | None = Field(
        description=(
            "learned (call pace of this queue), configured_duration (cold start) or "
            "general_average (cold start of a queue with neither a duration nor history)"
        )
    )
    sample_count: int
    pace_minutes: float | None
    doctor_started_at: datetime | None
    doctor_usual_start: str | None = Field(description="Local HH:MM, when learned.")
    observed_at: datetime | None


class QueueTicketView(BaseModel):
    """What the client may know about their own turn; nothing about other patients."""

    queue_entry_id: UUID
    expected_revision: int
    queue_id: UUID
    queue_display_name: str
    location_name: str | None
    subject_party_id: UUID
    subject_display_name: str
    service_date: date
    ticket_number: int
    status: str
    present: bool
    passed_while_remote: bool
    now_serving_number: int | None = Field(description="«Van por el …»")
    ahead: TurnsAheadView | None
    estimate: TurnEstimateView
    on_hold: bool = Field(
        default=False,
        description=(
            "The client stepped out (recall hold): the turn keeps its place and is not "
            "called until released (queue_release_recall_hold with recall_hold_id)."
        ),
    )
    recall_hold_id: UUID | None = None
    hold_kind: Literal["until_time", "until_event", "until_customer_initiates"] | None = None
    hold_until_at: datetime | None = None
    queue_session_id: UUID | None = Field(
        default=None, description="Session (tanda) of the turn; numbers restart per session."
    )
    session_display_name: str | None = Field(default=None, description="«Mañana», «Tarde».")
    planned_start_at: datetime | None = Field(
        default=None,
        description="When the session (else the clinic) starts that day, as planned.",
    )
    reported_start_at: datetime | None = Field(
        default=None,
        description=(
            "Set when the desk reported a later start (queue_session_delay_report): «la "
            "doctora empieza a las 10:00». The range already uses it."
        ),
    )
    approaching_ahead: int = Field(
        default=2,
        description=(
            "A remote turn is told «ya casi le toca» when this many people remain ahead "
            "(queue policy approaching_ahead_present)."
        ),
    )
    approaching_lead_minutes: int = Field(
        default=60,
        description=(
            "... or when the likely call is this many minutes away, whichever comes first "
            "(queue policy approaching_lead_minutes)."
        ),
    )
    missed_turn: Literal["keep_place", "lose_place"] = Field(
        default="keep_place",
        description=(
            "The rule of this turn's own queue (policy missed_turn) when the client is not "
            "there when called: keep_place = the turn keeps its place and goes in on "
            "arrival; lose_place = the turn loses its place and is served by arrival time "
            "when the client arrives (turn_order). Read-only, for «llego tarde»."
        ),
    )
    ticket_code: str | None = Field(
        default=None,
        description=(
            "The code the waiting-room screen shows: the queue's letter(s) and the number "
            "(«B7»), or the bare number when the queue has no letter. Say this to the client."
        ),
    )
    now_serving_code: str | None = Field(
        default=None, description="«Van por el B6»: now_serving_number with the letter."
    )

    @classmethod
    def from_contract(cls, item: QueueTicket) -> "QueueTicketView":
        estimate = item.estimate
        return cls(
            queue_entry_id=item.queue_entry_id,
            expected_revision=item.revision,
            queue_id=item.queue_id,
            queue_display_name=item.queue_display_name,
            location_name=item.location_name,
            subject_party_id=item.subject_party_id,
            subject_display_name=item.subject_display_name,
            service_date=item.service_date,
            ticket_number=item.ticket_number,
            status=item.status,
            present=item.present,
            passed_while_remote=item.passed_while_remote,
            now_serving_number=item.now_serving_number,
            ahead=(
                TurnsAheadView(
                    total=item.ahead.total, on_site=item.ahead.on_site, remote=item.ahead.remote
                )
                if item.ahead is not None
                else None
            ),
            estimate=TurnEstimateView(
                state=estimate.state,  # type: ignore[arg-type]
                earliest_at=estimate.earliest_at,
                likely_at=estimate.likely_at,
                latest_at=estimate.latest_at,
                recommended_arrival_at=estimate.recommended_arrival_at,
                basis=estimate.basis,
                sample_count=estimate.sample_count,
                pace_minutes=estimate.pace_minutes,
                doctor_started_at=estimate.doctor_started_at,
                doctor_usual_start=estimate.doctor_usual_start,
                observed_at=estimate.observed_at,
            ),
            on_hold=item.on_hold,
            recall_hold_id=item.recall_hold_id,
            hold_kind=item.hold_kind,  # type: ignore[arg-type]
            hold_until_at=item.hold_until_at,
            queue_session_id=item.queue_session_id,
            session_display_name=item.session_display_name,
            planned_start_at=item.planned_start_at,
            reported_start_at=item.reported_start_at,
            approaching_ahead=item.approaching_ahead,
            approaching_lead_minutes=item.approaching_lead_minutes,
            missed_turn=item.missed_turn,  # type: ignore[arg-type]
            ticket_code=item.ticket_code,
            now_serving_code=item.now_serving_code,
        )


class ArriveTurnBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(gt=0)


class TurnPolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ordering: Literal["arrival", "appointment_first"]
    remote_tickets: bool
    remote_open_at: time | None = Field(
        default=None, description="Local time remote turns open; null = the clinic's opening."
    )
    on_site_reserved_percent: int = Field(ge=0, le=100)
    daily_cap: int | None = Field(default=None, gt=0)
    max_tickets_per_contact_per_day: int = Field(ge=1, le=10)
    missed_turn: Literal["keep_place", "lose_place"]
    approaching_ahead_present: int = Field(ge=1, le=10)
    approaching_lead_minutes: int = Field(ge=5, le=240)
    max_auto_notices_per_ticket: int = Field(ge=0, le=10)
    visitor_every_n_patients: int = Field(
        default=3,
        ge=0,
        le=20,
        description=(
            "A visitor turn (visitador médico) is seen after every n patients; "
            "0 = visitors after every patient. Omitted = 3 (owner default)."
        ),
    )
    advance_days: int | None = Field(
        default=None,
        ge=0,
        le=MAX_ADVANCE_DAYS,
        description=(
            "Days ahead a turn may be taken for (0 = today only). Omitted on PUT = keep the "
            "current value. Queues created since 2026-11-14 start at 7, older ones at 0."
        ),
    )
    day_before_notice_at: time | None = Field(
        default=DEFAULT_DAY_BEFORE_NOTICE_AT,
        description=(
            "Local time of the day-before notice (queue_turn_day_before) for turns of the "
            "next day; null = no day-before notice. Omitted on PUT = keep the current value."
        ),
    )
    minutes_per_patient: int | None = Field(
        default=None,
        ge=3,
        le=240,
        description=(
            "The owner's rough minutes per patient («de 15 a 30 minutos» → 22): the "
            "estimator's starting point until this queue's own calls replace it; null = not "
            "said (the service's duration, else the general average). Omitted on PUT = keep."
        ),
    )
    receives_visitors: bool = Field(
        default=True,
        description=(
            "The professional receives visitadores médicos (informational; the desk still "
            "marks visitor turns). Omitted on PUT = keep the current value."
        ),
    )
    visitor_minutes: int | None = Field(
        default=None,
        ge=1,
        le=120,
        description=(
            "About how long one visitor takes (informational); null = not said. Omitted on "
            "PUT = keep the current value."
        ),
    )
    visitor_slot: Literal["between", "start", "end"] = Field(
        default="between",
        description=(
            "When visitor turns are called: between patients (one every "
            "visitor_every_n_patients), all at the start before the patients, or all at the "
            "end after them. Omitted on PUT = keep the current value."
        ),
    )

    def to_policy(self) -> QueueTurnPolicy:
        return QueueTurnPolicy(
            ordering=TurnOrdering(self.ordering),
            remote_tickets=self.remote_tickets,
            remote_open_at=self.remote_open_at,
            on_site_reserved_percent=self.on_site_reserved_percent,
            daily_cap=self.daily_cap,
            max_tickets_per_contact_per_day=self.max_tickets_per_contact_per_day,
            missed_turn=MissedTurn(self.missed_turn),
            approaching_ahead_present=self.approaching_ahead_present,
            approaching_lead_minutes=self.approaching_lead_minutes,
            max_auto_notices_per_ticket=self.max_auto_notices_per_ticket,
            visitor_every_n_patients=self.visitor_every_n_patients,
            advance_days=self.advance_days or 0,
            day_before_notice_at=self.day_before_notice_at,
            minutes_per_patient=self.minutes_per_patient,
            receives_visitors=self.receives_visitors,
            visitor_minutes=self.visitor_minutes,
            visitor_slot=VisitorSlot(self.visitor_slot),
        )

    def inherited_fields(self) -> frozenset[str]:
        """Fields added after the first policy (ADR 0030, 2026-11-17) that the caller did
        not send keep their stored value: an older client never erases them."""

        return frozenset(
            name
            for name in (
                "advance_days",
                "day_before_notice_at",
                "minutes_per_patient",
                "receives_visitors",
                "visitor_minutes",
                "visitor_slot",
            )
            if name not in self.model_fields_set
        )


class UpdateTurnPolicyBody(TurnPolicyBody):
    expected_revision: int = Field(
        ge=0, description="0 creates the first stored policy (owner defaults until then)."
    )


class TurnPolicyView(TurnPolicyBody):
    queue_id: UUID
    revision: int = Field(description="0 = nothing stored: these are the owner defaults.")

    @classmethod
    def from_stored(cls, queue_id: UUID, stored: StoredTurnPolicy) -> "TurnPolicyView":
        policy = stored.policy
        return cls(
            queue_id=queue_id,
            revision=stored.revision,
            ordering=policy.ordering.value,
            remote_tickets=policy.remote_tickets,
            remote_open_at=policy.remote_open_at,
            on_site_reserved_percent=policy.on_site_reserved_percent,
            daily_cap=policy.daily_cap,
            max_tickets_per_contact_per_day=policy.max_tickets_per_contact_per_day,
            missed_turn=policy.missed_turn.value,
            approaching_ahead_present=policy.approaching_ahead_present,
            approaching_lead_minutes=policy.approaching_lead_minutes,
            max_auto_notices_per_ticket=policy.max_auto_notices_per_ticket,
            visitor_every_n_patients=policy.visitor_every_n_patients,
            advance_days=policy.advance_days,
            day_before_notice_at=policy.day_before_notice_at,
            minutes_per_patient=policy.minutes_per_patient,
            receives_visitors=policy.receives_visitors,
            visitor_minutes=policy.visitor_minutes,
            visitor_slot=policy.visitor_slot.value,
        )


def add_turn_routes(
    router: APIRouter,
    *,
    tickets: TurnTicketReader,
    arrival: ArriveTurnExecutor,
    policies: TurnPolicyExecutor,
    authenticated_actor: Callable[[Request], Awaitable[ActorContext]],
) -> None:
    async def list_mine(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
        inbound_contact: InboundContactHeader = None,
    ) -> tuple[QueueTicketView, ...]:
        require_capability(actor, "queue.read_own")
        sender = admit_inbound_contact(inbound_contact, actor)
        if sender is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="inbound_contact_required: send X-RE-Inbound-Contact for the sender",
            )
        response.headers["Cache-Control"] = "no-store"
        items = await tickets.holder_tickets(actor.organization_id, sender)
        return tuple(QueueTicketView.from_contract(item) for item in items)

    async def ticket_status(
        queue_entry_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
        inbound_contact: InboundContactHeader = None,
    ) -> QueueTicketView:
        require_capability(actor, "queue.status")
        sender = admit_inbound_contact(inbound_contact, actor)
        response.headers["Cache-Control"] = "no-store"
        item = await tickets.ticket(
            actor.organization_id,
            actor.principal_id,
            queue_entry_id,
            allow_subject_override=actor.allows(SUBJECT_OVERRIDE_PERMISSION),
            inbound_contact=sender,
        )
        return QueueTicketView.from_contract(item)

    async def arrive(
        queue_entry_id: UUID,
        body: ArriveTurnBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> QueueEntryView:
        require_capability(actor, "queue.arrive")
        sender = admit_inbound_contact(inbound_contact, actor)
        entry = await arrive_turn(
            arrival,
            ArriveTurnCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                queue_entry_id=queue_entry_id,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
                allow_subject_override=actor.allows(SUBJECT_OVERRIDE_PERMISSION),
                inbound_contact=sender,
            ),
        )
        return QueueEntryView.from_contract(entry)

    async def read_policy(
        queue_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
    ) -> TurnPolicyView:
        require_capability(actor, "queue.read_configuration")
        stored = await policies.read_policy(actor.organization_id, queue_id)
        return TurnPolicyView.from_stored(queue_id, stored)

    async def update_policy(
        queue_id: UUID,
        body: UpdateTurnPolicyBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> TurnPolicyView:
        require_capability(actor, "queue.configure_policy")
        stored = await policies.update_policy(
            UpdateTurnPolicyCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                queue_id=queue_id,
                policy=body.to_policy(),
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
                inherit=body.inherited_fields(),
            )
        )
        return TurnPolicyView.from_stored(queue_id, stored)

    add_capability_route(
        router,
        "/queue-tickets/mine",
        list_mine,
        capability="queue.read_own",
        methods=["GET"],
        operation_id="queue_tickets_list_mine",
        summary="The attested holder's turns of today and later days",
        description=(
            "Requires X-RE-Inbound-Contact. Active turns (waiting, called, serving) of today "
            "and later days of the Party that currently possesses the sender's own number, "
            "of the people it represents (appointments.manage) and of the people without a "
            "number of their own whose turn this number took; each with its number, session, "
            "the number being served in that session, how many are ahead and the engine's "
            "advisory range. Use expected_revision with queue_ticket_arrive or queue_leave."
        ),
        response_model=tuple[QueueTicketView, ...],
        responses={400: {"model": ErrorEnvelope, "description": "Sender attestation missing"}},
    )
    add_capability_route(
        router,
        "/queue-entries/{queue_entry_id}/ticket",
        ticket_status,
        capability="queue.status",
        methods=["GET"],
        operation_id="queue_ticket_status",
        summary="One turn as its client sees it",
        description=(
            "Number, number being served, people ahead (present/remote) and the advisory "
            "range. With X-RE-Inbound-Contact the turn must be the sender's own, of a person "
            "it represents, or one its number took for someone without a number. Times are "
            "a range from the engine; never quote a time it did not give."
        ),
        response_model=QueueTicketView,
    )
    add_capability_route(
        router,
        "/queue-entries/{queue_entry_id}/arrive",
        arrive,
        capability="queue.arrive",
        methods=["POST"],
        operation_id="queue_ticket_arrive",
        summary="«Ya llegué»: a remote turn of today records the client's arrival",
        description=(
            "Keeps the turn's number and place; a turn passed over while away is called "
            "next. Marks the appointment's attendance when the turn has one. Repeating it "
            "for a turn already present changes nothing."
        ),
        response_model=QueueEntryView,
    )
    add_capability_route(
        router,
        "/queues/{queue_id}/policy",
        read_policy,
        capability="queue.read_configuration",
        methods=["GET"],
        operation_id="queue_service_policy_read",
        summary="Read a queue's turn policy (owner defaults when none is stored)",
        response_model=TurnPolicyView,
    )
    add_capability_route(
        router,
        "/queues/{queue_id}/policy",
        update_policy,
        capability="queue.configure_policy",
        methods=["PUT"],
        operation_id="queue_service_policy_update",
        summary="Replace a queue's turn policy",
        description=(
            "Ordering, remote turns, opening time, walk-in reserve, daily cap, turns per "
            "number, missed-turn rule and notice thresholds. expected_revision 0 stores the "
            "first policy."
        ),
        response_model=TurnPolicyView,
    )
