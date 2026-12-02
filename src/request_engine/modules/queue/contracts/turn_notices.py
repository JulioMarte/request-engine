"""Turn notices the queue says are due now (design ``fila`` §3.4).

Queue decides *what* is due from its own facts (order, presence, calls, the estimate it
gave); Communications decides whether it is still new (dedupe), within the per-turn cap
and how it is delivered; Channels writes the text and holds it back while a person of
the team has the chat. Nothing here is authority: a notice never changes a turn.
"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from request_engine.modules.queue.contracts.turns import TurnEstimate, TurnsAhead

# Automatic notices count against ``max_auto_notices_per_ticket``; a cancelled day
# is told regardless.
CAPPED_TURN_NOTICES = frozenset(
    {
        "queue_turn_approaching",
        "queue_turn_window_changed",
        "queue_turn_next",
        "queue_called",
        "queue_doctor_delayed",
    }
)


@dataclass(frozen=True, slots=True)
class TurnClosure:
    """A closed day (ADR 0030, F7) as Catalog (location) or Booking (provider) told it.

    Queue releases the waiting turns whose whole session (or day) the range covers and
    answers the ``queue_turn_released`` notices of every turn released by this closure
    (also those released by an earlier attempt, so a retry tells nobody twice and loses
    nobody: Communications dedupes per turn and purpose).
    """

    organization_id: UUID
    kind: str  # location_closed | resource_unavailable
    closure_id: UUID
    location_id: UUID | None
    resource_id: UUID | None
    start_at: datetime
    end_at: datetime
    patient_reason: str | None = None


@dataclass(frozen=True, slots=True)
class TurnNotice:
    organization_id: UUID
    queue_entry_id: UUID
    recipient_party_id: UUID
    purpose: str
    # Window changes allow 2 per turn; every other purpose 1.
    max_per_purpose: int
    max_auto_per_turn: int
    render_context: dict[str, object]
    expires_at: datetime
    # Skip when a notice of this purpose was already created for the turn.
    unless_sent: str | None = None
    # The range this notice tells (logged as told once the notice is created).
    estimate: TurnEstimate | None = None
    ahead: TurnsAhead | None = None
    # Dedupe per occurrence instead of per purpose count (``queue_hold_return``: once per
    # recall hold, so a patient who steps out twice is told twice).
    dedupe_token: str | None = None
