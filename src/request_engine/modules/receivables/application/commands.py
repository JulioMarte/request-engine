"""Receivable commands and queries (application boundary; no transport types)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from request_engine.modules.receivables.domain.reminders import (
    ReceivableStatus,
    ReminderPolicy,
    Resolution,
)
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.inbound_contact import InboundContact


@dataclass(frozen=True, slots=True)
class CustomerReference:
    """How the external system names the customer; resolved only to existing Parties."""

    party_id: UUID | None = None
    cedula: str | None = None
    phone: str | None = None
    email: str | None = None


@dataclass(frozen=True, slots=True)
class UpsertReceivableCommand:
    external_ref: str
    customer: CustomerReference
    amount: Decimal
    currency: str
    concept: str
    due_date: date
    status: ReceivableStatus
    payment_url: str | None
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class PlannedNoticeView:
    purpose: str
    due_at: datetime


@dataclass(frozen=True, slots=True)
class Receivable:
    receivable_id: UUID
    external_ref: str
    party_id: UUID | None
    party_display_name: str | None
    resolution: Resolution
    amount: Decimal
    currency: str
    concept: str
    due_date: date
    status: ReceivableStatus
    status_source: str
    payment_url: str | None
    revision: int
    created_at: datetime
    updated_at: datetime
    settled_at: datetime | None
    planned_notices: tuple[PlannedNoticeView, ...]


@dataclass(frozen=True, slots=True)
class UpsertReceivableResult:
    receivable: Receivable
    created: bool
    changed: bool


@dataclass(frozen=True, slots=True)
class SettleReceivableCommand:
    receivable_id: UUID
    target_status: ReceivableStatus
    expected_revision: int
    idempotency_key: str
    note: str | None


@dataclass(frozen=True, slots=True)
class ReceivableListQuery:
    status: ReceivableStatus | None
    party_id: UUID | None
    unresolved_only: bool
    due_from: date | None
    due_to: date | None
    limit: int
    after: UUID | None


@dataclass(frozen=True, slots=True)
class ReceivablePage:
    items: tuple[Receivable, ...]
    next_after: UUID | None


@dataclass(frozen=True, slots=True)
class ReminderPolicyState:
    policy: ReminderPolicy
    effective_timezone: str
    revision: int


@dataclass(frozen=True, slots=True)
class ReplaceReminderPolicyCommand:
    enabled: bool
    days_before: int
    on_due_date: bool
    overdue_every_days: int
    overdue_max: int
    send_local_time: time
    timezone: str | None
    allowed_payment_domains: tuple[str, ...]
    expected_revision: int
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class SetReminderOptOutCommand:
    party_id: UUID
    opted_out: bool
    idempotency_key: str


class ReceivableCommands(Protocol):
    async def upsert(
        self, actor: ActorContext, command: UpsertReceivableCommand
    ) -> UpsertReceivableResult: ...

    async def settle(self, actor: ActorContext, command: SettleReceivableCommand) -> Receivable: ...

    async def replace_policy(
        self, actor: ActorContext, command: ReplaceReminderPolicyCommand
    ) -> ReminderPolicyState: ...

    async def set_opt_out(self, actor: ActorContext, command: SetReminderOptOutCommand) -> bool: ...


class ReceivableReader(Protocol):
    async def list_receivables(
        self, actor: ActorContext, query: ReceivableListQuery
    ) -> ReceivablePage: ...

    async def read_receivable(self, actor: ActorContext, receivable_id: UUID) -> Receivable: ...

    async def list_mine(
        self, actor: ActorContext, sender: InboundContact, limit: int
    ) -> tuple[Receivable, ...]: ...

    async def read_policy(self, actor: ActorContext) -> ReminderPolicyState: ...
