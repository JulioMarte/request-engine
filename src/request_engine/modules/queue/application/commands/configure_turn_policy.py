from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from request_engine.modules.queue.domain.turn_policy import QueueTurnPolicy, StoredTurnPolicy


@dataclass(frozen=True, slots=True)
class UpdateTurnPolicyCommand:
    organization_id: UUID
    principal_id: UUID
    queue_id: UUID
    policy: QueueTurnPolicy
    expected_revision: int
    idempotency_key: str
    # Policy fields the caller did not send: they keep their current stored value (ADR
    # 0030 fields added after clients were written; a client that does not know them
    # must not reset them).
    inherit: frozenset[str] = field(default_factory=lambda: frozenset[str]())


class TurnPolicyExecutor(Protocol):
    async def read_policy(self, organization_id: UUID, queue_id: UUID) -> StoredTurnPolicy: ...

    async def update_policy(self, command: UpdateTurnPolicyCommand) -> StoredTurnPolicy: ...
