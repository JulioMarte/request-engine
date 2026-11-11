from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.queue.contracts.queue_order import QueueOrderResult
from request_engine.modules.queue.domain.turn_ordering import TurnPriority


@dataclass(frozen=True, slots=True)
class PlaceTurnCommand:
    """Put a waiting turn just before another waiting turn of the same day (None = last)."""

    organization_id: UUID
    principal_id: UUID
    queue_entry_id: UUID
    before_queue_entry_id: UUID | None
    expected_revision: int
    idempotency_key: str
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class SetTurnPriorityCommand:
    organization_id: UUID
    principal_id: UUID
    queue_entry_id: UUID
    priority: TurnPriority
    expected_revision: int
    idempotency_key: str
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ReturnToWaitingCommand:
    """A called turn whose patient is not at the desk goes back to the waiting line.

    ``placement``: ``keep_place`` (its derived place), ``next`` (before today's current
    head) or ``end``.
    """

    organization_id: UUID
    principal_id: UUID
    queue_entry_id: UUID
    placement: str
    expected_revision: int
    idempotency_key: str
    reason: str | None = None


class QueueOrderExecutor(Protocol):
    async def place(self, command: PlaceTurnCommand) -> QueueOrderResult: ...

    async def set_priority(self, command: SetTurnPriorityCommand) -> QueueOrderResult: ...

    async def return_to_waiting(self, command: ReturnToWaitingCommand) -> QueueOrderResult: ...
