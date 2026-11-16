from dataclasses import dataclass
from datetime import date
from typing import Literal, Protocol
from uuid import UUID

from request_engine.modules.queue.contracts.service_queue import QueueEntry
from request_engine.platform.security.inbound_contact import InboundContact

TurnPresence = Literal["remote", "on_site"]
JoinedVia = Literal["staff", "agent", "self"]


@dataclass(frozen=True, slots=True)
class JoinQueueCommand:
    organization_id: UUID
    principal_id: UUID
    queue_id: UUID
    subject_party_id: UUID
    idempotency_key: str
    reservation_id: UUID | None = None
    offering_id: UUID | None = None
    allow_subject_override: bool = False
    presence: TurnPresence = "on_site"
    service_date: date | None = None
    queue_session_id: UUID | None = None
    arrival_lead_minutes: int | None = None
    joined_via: JoinedVia = "self"
    inbound_contact: InboundContact | None = None
    # F7g: optional closed priority kind of the new turn (caller holds queue.set_priority).
    priority: str | None = None
    priority_reason: str | None = None


class JoinQueueExecutor(Protocol):
    async def join_queue(self, command: JoinQueueCommand) -> QueueEntry: ...


async def join_queue(executor: JoinQueueExecutor, command: JoinQueueCommand) -> QueueEntry:
    """Join an active FIFO service queue exactly once for this command identity."""

    return await executor.join_queue(command)
