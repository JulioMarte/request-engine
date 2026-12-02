from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.queue.contracts.service_queue import QueueEntry
from request_engine.platform.security.inbound_contact import InboundContact


@dataclass(frozen=True, slots=True)
class ArriveTurnCommand:
    """«Ya llegué»: a remote turn of today records the client's physical arrival."""

    organization_id: UUID
    principal_id: UUID
    queue_entry_id: UUID
    expected_revision: int
    idempotency_key: str
    allow_subject_override: bool = False
    inbound_contact: InboundContact | None = None


class ArriveTurnExecutor(Protocol):
    async def arrive_turn(self, command: ArriveTurnCommand) -> QueueEntry: ...


async def arrive_turn(executor: ArriveTurnExecutor, command: ArriveTurnCommand) -> QueueEntry:
    if not command.idempotency_key:
        raise ValueError("idempotency_key is required")
    if command.expected_revision <= 0:
        raise ValueError("expected_revision must be positive")
    return await executor.arrive_turn(command)
