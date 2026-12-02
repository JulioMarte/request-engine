from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.receivables.application.commands import (
    Receivable,
    ReminderPolicyState,
)


class CustomerReferenceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    party_id: UUID | None = Field(default=None, description="An existing Party of the business.")
    cedula: str | None = Field(default=None, max_length=32, description="11 digits.")
    phone: str | None = Field(default=None, max_length=32, description="E.164, e.g. +18095550101")
    email: str | None = Field(default=None, max_length=320)


class UpsertReceivableBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    customer: CustomerReferenceBody
    amount: Decimal = Field(description='Positive, at most 2 decimals, e.g. "1500.00".')
    currency: str = Field(min_length=3, max_length=3, description="ISO 4217, e.g. DOP.")
    concept: str = Field(
        min_length=1,
        max_length=140,
        description="Short and non-clinical, e.g. «Consulta del 3 de noviembre».",
    )
    due_date: date
    status: Literal["pending", "paid", "cancelled"] = "pending"
    payment_url: str | None = Field(
        default=None,
        max_length=2048,
        description="https link on a domain the business authorized (reminder policy).",
    )


class PlannedNoticeView(BaseModel):
    purpose: Literal["payment_due_soon", "payment_due_today", "payment_overdue"]
    due_at: datetime


class ReceivableView(BaseModel):
    receivable_id: UUID
    external_ref: str
    party_id: UUID | None
    party_display_name: str | None
    resolution: Literal["party_id", "cedula", "phone", "email", "unresolved"]
    amount: str
    currency: str
    concept: str
    due_date: date
    status: Literal["pending", "paid", "cancelled"]
    status_source: Literal["integration", "staff"]
    payment_url: str | None
    revision: int
    created_at: datetime
    updated_at: datetime
    settled_at: datetime | None
    planned_notices: tuple[PlannedNoticeView, ...]

    @classmethod
    def from_contract(cls, item: Receivable) -> ReceivableView:
        return cls(
            receivable_id=item.receivable_id,
            external_ref=item.external_ref,
            party_id=item.party_id,
            party_display_name=item.party_display_name,
            resolution=item.resolution.value,
            amount=str(item.amount),
            currency=item.currency,
            concept=item.concept,
            due_date=item.due_date,
            status=item.status.value,
            status_source=item.status_source,  # type: ignore[arg-type]
            payment_url=item.payment_url,
            revision=item.revision,
            created_at=item.created_at,
            updated_at=item.updated_at,
            settled_at=item.settled_at,
            planned_notices=tuple(
                PlannedNoticeView(purpose=n.purpose, due_at=n.due_at)  # type: ignore[arg-type]
                for n in item.planned_notices
            ),
        )


class OwnReceivableView(BaseModel):
    """What the holder's assistant may tell the patient: no staff provenance."""

    receivable_id: UUID
    concept: str
    amount: str
    currency: str
    due_date: date
    payment_url: str | None
    overdue: bool

    @classmethod
    def from_contract(cls, item: Receivable, today: date) -> OwnReceivableView:
        return cls(
            receivable_id=item.receivable_id,
            concept=item.concept,
            amount=str(item.amount),
            currency=item.currency,
            due_date=item.due_date,
            payment_url=item.payment_url,
            overdue=item.due_date < today,
        )


class ReceivablePageView(BaseModel):
    items: tuple[ReceivableView, ...]
    next_after: UUID | None


class SettleReceivableBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(gt=0)
    note: str | None = Field(default=None, min_length=1, max_length=250)


class ReminderPolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0, description="0 when the business has no policy yet.")
    enabled: bool = True
    days_before: int = Field(default=3, ge=0, le=30)
    on_due_date: bool = True
    overdue_every_days: int = Field(default=3, ge=1, le=30)
    overdue_max: int = Field(default=1, ge=0, le=10)
    send_local_time: time = time(9, 0)
    timezone: str | None = Field(default=None, max_length=64)
    allowed_payment_domains: list[str] = Field(default_factory=list, max_length=20)


class ReminderPolicyView(BaseModel):
    enabled: bool
    days_before: int
    on_due_date: bool
    overdue_every_days: int
    overdue_max: int
    send_local_time: time
    timezone: str | None
    effective_timezone: str
    allowed_payment_domains: tuple[str, ...]
    revision: int

    @classmethod
    def from_contract(cls, state: ReminderPolicyState) -> ReminderPolicyView:
        policy = state.policy
        return cls(
            enabled=policy.enabled,
            days_before=policy.days_before,
            on_due_date=policy.on_due_date,
            overdue_every_days=policy.overdue_every_days,
            overdue_max=policy.overdue_max,
            send_local_time=policy.send_local_time,
            timezone=policy.timezone,
            effective_timezone=state.effective_timezone,
            allowed_payment_domains=policy.allowed_payment_domains,
            revision=state.revision,
        )


class ReminderOptOutBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    opted_out: bool


class ReminderOptOutView(BaseModel):
    party_id: UUID
    opted_out: bool
