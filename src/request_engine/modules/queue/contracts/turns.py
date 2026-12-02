"""What a client may see of their own turn (design ``fila`` §3.2 ``QueueTicketView``).

Nothing here identifies another patient: the number being served, counts and the
client's own range only (``docs/v3/29-*`` §16).
"""

from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID


@dataclass(frozen=True, slots=True)
class TurnsAhead:
    total: int
    on_site: int
    remote: int


@dataclass(frozen=True, slots=True)
class TurnEstimate:
    """Advisory range for the client's call; never an exact time.

    ``state``: ``known`` (learned pace), ``cold_start`` (configured service duration,
    wide range), ``doctor_not_started`` (range starts at the professional's usual start),
    ``unknown`` (only «N ahead»: no range is given).
    """

    state: str
    earliest_at: datetime | None = None
    likely_at: datetime | None = None
    latest_at: datetime | None = None
    recommended_arrival_at: datetime | None = None
    basis: str | None = None
    sample_count: int = 0
    pace_minutes: float | None = None
    doctor_started_at: datetime | None = None
    doctor_usual_start: str | None = None
    observed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class QueueTicket:
    queue_entry_id: UUID
    revision: int
    queue_id: UUID
    queue_display_name: str
    location_name: str | None
    subject_party_id: UUID
    subject_display_name: str
    service_date: date
    ticket_number: int
    status: str
    present: bool
    passed_while_remote: bool
    now_serving_number: int | None
    ahead: TurnsAhead | None
    estimate: TurnEstimate
    # F7g: the client stepped out (recall hold); the turn keeps its place meanwhile.
    recall_hold_id: UUID | None = None
    hold_kind: str | None = None
    hold_until_at: datetime | None = None
    # ADR 0030: the session (tanda) of the turn and when its consultation starts: planned
    # (session start, else the clinic's opening) and reported by the desk (a delay).
    queue_session_id: UUID | None = None
    session_display_name: str | None = None
    planned_start_at: datetime | None = None
    reported_start_at: datetime | None = None
    # «Ya casi le toca» goes to a remote turn when this many people remain ahead (the
    # queue's policy, 2 by default): what the conversation promises («le escribo cuando
    # falten 2»).
    approaching_ahead: int = 2
    # ... or when the likely call is this many minutes away, whichever comes first (policy
    # approaching_lead_minutes, 60 by default: «le escribo más o menos una hora antes»).
    approaching_lead_minutes: int = 60
    # What happens to a turn not there when called (policy missed_turn, «keep_place» by
    # default): the assistant tells «llego tarde» the rule of HIS queue (audit 2026-12-01).
    missed_turn: str = "keep_place"
    # Waiting-room screen (2026-11-26): the queue's letter(s) and the code the room shows
    # («B7»; the bare number without a letter), also for «van por el B6».
    display_code: str | None = None
    ticket_code: str | None = None
    now_serving_code: str | None = None

    @property
    def on_hold(self) -> bool:
        return self.recall_hold_id is not None
