"""Recurring charge plans: commands, queries and views (application boundary, N6)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from request_engine.modules.receivables.application.commands import CustomerReference
from request_engine.modules.receivables.domain.reminders import Resolution


class PlanStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    CANCELLED = "cancelled"
    COMPLETED = "completed"


class PlanTransition(StrEnum):
    PAUSE = "pause"
    RESUME = "resume"
    CANCEL = "cancel"


@dataclass(frozen=True, slots=True)
class CreatePlanCommand:
    """Staff create a plan for an existing Party of the business."""

    party_id: UUID
    amount: Decimal
    currency: str
    concept: str
    rrule: str
    start_date: date
    payment_url: str | None
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class UpsertPlanCommand:
    """The billing integration reports a plan by its own reference."""

    external_ref: str
    customer: CustomerReference
    amount: Decimal
    currency: str
    concept: str
    rrule: str
    start_date: date
    payment_url: str | None
    status: PlanStatus
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class TransitionPlanCommand:
    plan_id: UUID
    transition: PlanTransition
    expected_revision: int
    cancel_pending: bool
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class ReceivablePlan:
    plan_id: UUID
    external_ref: str | None
    party_id: UUID | None
    party_display_name: str | None
    resolution: Resolution
    amount: Decimal
    currency: str
    concept: str
    payment_url: str | None
    rrule: str
    start_date: date
    status: PlanStatus
    generated_through: date | None
    next_occurrence: date | None
    revision: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class UpsertPlanResult:
    plan: ReceivablePlan
    created: bool
    changed: bool
