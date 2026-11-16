"""Commands of a queue's sessions (tandas), its delays and the desk's turns (ADR 0030)."""

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Literal, Protocol
from uuid import UUID

from request_engine.modules.queue.contracts.service_queue import QueueEntry
from request_engine.modules.queue.domain.turn_sessions import QueueSession


@dataclass(frozen=True, slots=True)
class SessionDefinition:
    display_name: str
    iso_weekdays: tuple[int, ...]
    starts_at: time
    ends_at: time | None = None
    turn_cap: int | None = None
    remote_opens_at: time | None = None


@dataclass(frozen=True, slots=True)
class CreateSessionCommand:
    organization_id: UUID
    principal_id: UUID
    queue_id: UUID
    definition: SessionDefinition
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class UpdateSessionCommand:
    organization_id: UUID
    principal_id: UUID
    queue_id: UUID
    session_id: UUID
    definition: SessionDefinition
    expected_revision: int
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class RemoveSessionCommand:
    organization_id: UUID
    principal_id: UUID
    queue_id: UUID
    session_id: UUID
    expected_revision: int
    idempotency_key: str


class SessionExecutor(Protocol):
    async def list_sessions(
        self, organization_id: UUID, queue_id: UUID, *, include_inactive: bool
    ) -> tuple[QueueSession, ...]: ...

    async def create_session(self, command: CreateSessionCommand) -> QueueSession: ...

    async def update_session(self, command: UpdateSessionCommand) -> QueueSession: ...

    async def remove_session(self, command: RemoveSessionCommand) -> QueueSession: ...


@dataclass(frozen=True, slots=True)
class ReportDelayCommand:
    organization_id: UUID
    principal_id: UUID
    queue_id: UUID
    service_date: date
    queue_session_id: UUID | None
    starts_at_local: time
    reason: str | None
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class ReportedDelay:
    delay_id: UUID
    queue_id: UUID
    queue_session_id: UUID | None
    service_date: date
    planned_start_at: datetime | None
    starts_at: datetime
    reason: str | None
    affected_turns: int
    created_at: datetime


class DelayExecutor(Protocol):
    async def report_delay(self, command: ReportDelayCommand) -> ReportedDelay: ...


@dataclass(frozen=True, slots=True)
class IssueTurnCommand:
    """The desk gives a turn to a patient by their Party (a phone call), F4."""

    organization_id: UUID
    principal_id: UUID
    queue_id: UUID
    subject_party_id: UUID
    presence: Literal["remote", "on_site"]
    service_date: date | None
    queue_session_id: UUID | None
    idempotency_key: str
    priority: str | None = None
    priority_reason: str | None = None


class IssueTurnExecutor(Protocol):
    async def issue_turn(self, command: IssueTurnCommand) -> QueueEntry: ...
