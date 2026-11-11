"""Desk order facts of a waiting turn (F7g, ``docs/v3/44-queue-order-facts.md``)."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

# Closed priority kinds: none, urgent, preferential, visitor.
TURN_PRIORITIES = ("none", "urgent", "preferential", "visitor")


@dataclass(frozen=True, slots=True)
class QueueOrderResult:
    """A waiting turn after a desk order command, with its derived position."""

    queue_entry_id: UUID
    queue_id: UUID
    status: str
    revision: int
    action: str  # "place" | "set_priority"
    priority: str
    priority_reason: str | None
    position: int | None
    before_queue_entry_id: UUID | None
    reason: str | None
    recorded_at: datetime
