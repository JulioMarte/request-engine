"""Recurring charge plans over HTTP (N6).

| operationId | method / path | capability |
|---|---|---|
| receivables_plan_create | POST /v1/receivables/plans | receivables.manage |
| receivables_plan_upsert | PUT /v1/receivables/plans/by-ref/{external_ref} | receivables.ingest |
| receivables_plans_list | GET /v1/receivables/plans | receivables.read |
| receivables_plan_read | GET /v1/receivables/plans/{plan_id} | receivables.read |
| receivables_plan_pause | POST /v1/receivables/plans/{plan_id}/pause | receivables.manage |
| receivables_plan_resume | POST /v1/receivables/plans/{plan_id}/resume | receivables.manage |
| receivables_plan_cancel | POST /v1/receivables/plans/{plan_id}/cancel | receivables.manage |
"""

from collections.abc import Awaitable, Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Protocol
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.receivables.api.models import CustomerReferenceBody as CustomerBody
from request_engine.modules.receivables.application.commands import CustomerReference
from request_engine.modules.receivables.application.plans import (
    CreatePlanCommand,
    PlanStatus,
    PlanTransition,
    ReceivablePlan,
    TransitionPlanCommand,
    UpsertPlanCommand,
    UpsertPlanResult,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import require_capability

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=250)]
Amount = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)]
RRule = Annotated[
    str,
    Field(
        min_length=1,
        max_length=200,
        description=(
            "RRULE subset: FREQ=WEEKLY|MONTHLY|YEARLY; INTERVAL; BYDAY (weekly); "
            "BYMONTHDAY (monthly/yearly, past month end = last day); COUNT or UNTIL=YYYYMMDD."
        ),
    ),
]


class PlanHandler(Protocol):
    async def create(self, actor: ActorContext, command: CreatePlanCommand) -> ReceivablePlan: ...

    async def upsert(self, actor: ActorContext, command: UpsertPlanCommand) -> UpsertPlanResult: ...

    async def transition(
        self, actor: ActorContext, command: TransitionPlanCommand
    ) -> ReceivablePlan: ...

    async def list_plans(
        self,
        actor: ActorContext,
        *,
        party_id: UUID | None,
        status: PlanStatus | None,
        limit: int,
    ) -> tuple[ReceivablePlan, ...]: ...

    async def read_plan(self, actor: ActorContext, plan_id: UUID) -> ReceivablePlan: ...


class CreatePlanBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    party_id: UUID
    amount: Amount
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    concept: str = Field(min_length=1, max_length=140)
    rrule: RRule
    start_date: date = Field(description="First period; not before the business's today.")
    payment_url: str | None = Field(default=None, max_length=2048)


class UpsertPlanBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer: CustomerBody
    amount: Amount
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    concept: str = Field(min_length=1, max_length=140)
    rrule: RRule
    start_date: date
    payment_url: str | None = Field(default=None, max_length=2048)
    status: Literal["active", "paused", "cancelled"] = "active"


class PlanTransitionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)


class CancelPlanBody(PlanTransitionBody):
    cancel_pending: bool = Field(
        default=False,
        description="Also cancel the plan's receivables still pending (and their reminders).",
    )


class ReceivablePlanView(BaseModel):
    plan_id: UUID
    external_ref: str | None
    party_id: UUID | None
    party_display_name: str | None
    resolution: str
    amount: str
    currency: str
    concept: str
    payment_url: str | None
    rrule: str
    start_date: date
    status: str
    generated_through: date | None
    next_occurrence: date | None
    revision: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_contract(cls, plan: ReceivablePlan) -> "ReceivablePlanView":
        return cls(
            plan_id=plan.plan_id,
            external_ref=plan.external_ref,
            party_id=plan.party_id,
            party_display_name=plan.party_display_name,
            resolution=plan.resolution.value,
            amount=f"{plan.amount:.2f}",
            currency=plan.currency,
            concept=plan.concept,
            payment_url=plan.payment_url,
            rrule=plan.rrule,
            start_date=plan.start_date,
            status=plan.status.value,
            generated_through=plan.generated_through,
            next_occurrence=plan.next_occurrence,
            revision=plan.revision,
            created_at=plan.created_at,
            updated_at=plan.updated_at,
        )


class ReceivablePlanPageView(BaseModel):
    items: tuple[ReceivablePlanView, ...]


def add_plan_routes(
    router: APIRouter,
    *,
    plans: PlanHandler,
    authenticated_actor: Callable[..., Awaitable[ActorContext]],
) -> None:

    async def create_plan(
        body: CreatePlanBody,
        idempotency_key: IdempotencyKey,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
    ) -> ReceivablePlanView:
        """Staff (or the agent under a staff delegation) start a recurring charge for an
        existing client: one receivable per period, each reminded like any receivable.
        Periods due within 45 days are generated at once, later ones on schedule."""
        require_capability(actor, "receivables.manage")
        plan = await plans.create(
            actor,
            CreatePlanCommand(
                party_id=body.party_id,
                amount=body.amount,
                currency=body.currency,
                concept=body.concept,
                rrule=body.rrule,
                start_date=body.start_date,
                payment_url=body.payment_url,
                idempotency_key=idempotency_key,
            ),
        )
        response.status_code = status.HTTP_201_CREATED
        return ReceivablePlanView.from_contract(plan)

    async def upsert_plan(
        external_ref: str,
        body: UpsertPlanBody,
        idempotency_key: IdempotencyKey,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
    ) -> ReceivablePlanView:
        """The billing integration reports a plan by its own reference (the body is the
        whole truth; rrule and start_date cannot change: 409). A changed amount, concept,
        link or customer applies to periods generated afterwards."""
        require_capability(actor, "receivables.ingest")
        result = await plans.upsert(
            actor,
            UpsertPlanCommand(
                external_ref=external_ref,
                customer=CustomerReference(
                    party_id=body.customer.party_id,
                    cedula=body.customer.cedula,
                    phone=body.customer.phone,
                    email=body.customer.email,
                ),
                amount=body.amount,
                currency=body.currency,
                concept=body.concept,
                rrule=body.rrule,
                start_date=body.start_date,
                payment_url=body.payment_url,
                status=PlanStatus(body.status),
                idempotency_key=idempotency_key,
            ),
        )
        response.status_code = status.HTTP_201_CREATED if result.created else status.HTTP_200_OK
        response.headers["X-RE-Plan-Changed"] = "true" if result.changed else "false"
        return ReceivablePlanView.from_contract(result.plan)

    async def list_plans(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
        party_id: UUID | None = None,
        plan_status: Annotated[
            Literal["active", "paused", "cancelled", "completed"] | None, Query(alias="status")
        ] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> ReceivablePlanPageView:
        require_capability(actor, "receivables.read")
        found = await plans.list_plans(
            actor,
            party_id=party_id,
            status=PlanStatus(plan_status) if plan_status else None,
            limit=limit,
        )
        response.headers["Cache-Control"] = "no-store"
        return ReceivablePlanPageView(
            items=tuple(ReceivablePlanView.from_contract(p) for p in found)
        )

    async def read_plan(
        plan_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
    ) -> ReceivablePlanView:
        require_capability(actor, "receivables.read")
        plan = await plans.read_plan(actor, plan_id)
        response.headers["Cache-Control"] = "no-store"
        return ReceivablePlanView.from_contract(plan)

    def transition_route(
        transition: PlanTransition,
    ) -> Callable[..., Awaitable[ReceivablePlanView]]:
        async def pause_or_resume(
            plan_id: UUID,
            body: PlanTransitionBody,
            idempotency_key: IdempotencyKey,
            actor: Annotated[ActorContext, Depends(authenticated_actor)],
        ) -> ReceivablePlanView:
            require_capability(actor, "receivables.manage")
            plan = await plans.transition(
                actor,
                TransitionPlanCommand(
                    plan_id=plan_id,
                    transition=transition,
                    expected_revision=body.expected_revision,
                    cancel_pending=False,
                    idempotency_key=idempotency_key,
                ),
            )
            return ReceivablePlanView.from_contract(plan)

        return pause_or_resume

    async def cancel_plan(
        plan_id: UUID,
        body: CancelPlanBody,
        idempotency_key: IdempotencyKey,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
    ) -> ReceivablePlanView:
        """Stop the plan for good (no more periods); optionally cancel the receivables it
        already generated that are still pending (their reminders stop)."""
        require_capability(actor, "receivables.manage")
        plan = await plans.transition(
            actor,
            TransitionPlanCommand(
                plan_id=plan_id,
                transition=PlanTransition.CANCEL,
                expected_revision=body.expected_revision,
                cancel_pending=body.cancel_pending,
                idempotency_key=idempotency_key,
            ),
        )
        return ReceivablePlanView.from_contract(plan)

    add_capability_route(
        router,
        "/plans",
        create_plan,
        capability="receivables.manage",
        methods=["POST"],
        operation_id="receivables_plan_create",
        response_model=ReceivablePlanView,
        status_code=status.HTTP_201_CREATED,
    )
    add_capability_route(
        router,
        "/plans",
        list_plans,
        capability="receivables.read",
        methods=["GET"],
        operation_id="receivables_plans_list",
        response_model=ReceivablePlanPageView,
    )
    add_capability_route(
        router,
        "/plans/by-ref/{external_ref}",
        upsert_plan,
        capability="receivables.ingest",
        methods=["PUT"],
        operation_id="receivables_plan_upsert",
        response_model=ReceivablePlanView,
    )
    add_capability_route(
        router,
        "/plans/{plan_id}",
        read_plan,
        capability="receivables.read",
        methods=["GET"],
        operation_id="receivables_plan_read",
        response_model=ReceivablePlanView,
    )
    for transition in (PlanTransition.PAUSE, PlanTransition.RESUME):
        add_capability_route(
            router,
            f"/plans/{{plan_id}}/{transition.value}",
            transition_route(transition),
            capability="receivables.manage",
            methods=["POST"],
            operation_id=f"receivables_plan_{transition.value}",
            response_model=ReceivablePlanView,
        )
    add_capability_route(
        router,
        "/plans/{plan_id}/cancel",
        cancel_plan,
        capability="receivables.manage",
        methods=["POST"],
        operation_id="receivables_plan_cancel",
        response_model=ReceivablePlanView,
    )
