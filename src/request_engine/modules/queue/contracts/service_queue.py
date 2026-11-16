from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from uuid import UUID


class QueueEntryStatus(StrEnum):
    WAITING = "waiting"
    CALLED = "called"
    SERVING = "serving"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    NO_SHOW = "no_show"


@dataclass(frozen=True, slots=True)
class QueueEntry:
    id: UUID
    queue_id: UUID
    subject_party_id: UUID
    status: QueueEntryStatus
    admitted_at: datetime
    called_at: datetime | None
    revision: int
    ticket_number: int | None = None
    service_date: date | None = None
    present: bool = True
    # ADR 0030: the session (tanda) of the turn; None = the whole day.
    queue_session_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class QueueStatus:
    queue_id: UUID
    queue_key: str
    display_name: str
    entry: QueueEntry | None
    entries_ahead: int | None
