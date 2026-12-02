"""A queue turn notice Communications is asked to create (design ``fila`` §3.4).

Queue decides what is due; Communications owns dedupe, the per-turn cap, channel policy
and dispatch. Composed by the worker entrypoint (no module imports the other).
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class TurnNoticeRequest:
    organization_id: UUID
    queue_entry_id: UUID
    recipient_party_id: UUID
    purpose: str
    max_per_purpose: int
    max_auto_per_turn: int
    counts_against_cap: bool
    render_context: dict[str, object]
    expires_at: datetime
    unless_sent: str | None = None
    # When set, the notice is deduplicated by this token (dedupe key
    # ``queue-entry:{entry}:{purpose}:{token}:v1``) instead of the purpose count.
    dedupe_token: str | None = None


class TurnNoticeIntent(Protocol):
    async def create_turn_notice(self, request: TurnNoticeRequest) -> bool: ...
