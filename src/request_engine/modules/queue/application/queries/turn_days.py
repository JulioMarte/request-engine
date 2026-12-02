"""Reads of a queue's days: where a turn can be taken, and how each session went (ADR 0030).

* availability (F3): per day, open or closed (and why), its sessions with cap, turns
  given and places left, and any reported later start. Counts only; no patient data.
* metrics (F10): per day and session, turns given (remote / in the room), called,
  served, absent, cancelled and released, first and last call, the median minutes
  between calls (the professional's pace) and the remote requests refused by a cap or
  by the day. What the owner's weekly proposal («¿pongo tope de 25?») is built on.
"""

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class SessionAvailability:
    queue_session_id: UUID | None
    display_name: str | None
    starts_at: time | None
    ends_at: time | None
    turn_cap: int | None
    remote_cap: int | None
    turns_given: int
    remote_turns_given: int
    places_left: int | None
    remote_places_left: int | None
    remote_opens_at: time | None
    planned_start_at: datetime | None
    reported_start_at: datetime | None


@dataclass(frozen=True, slots=True)
class DayAvailability:
    service_date: date
    open: bool
    closed_reason: str | None
    remote_turns: bool
    remote_refusal: str | None
    sessions: tuple[SessionAvailability, ...]


@dataclass(frozen=True, slots=True)
class QueueAvailability:
    queue_id: UUID
    today: date
    advance_days: int
    remote_tickets: bool
    days: tuple[DayAvailability, ...]


class TurnAvailabilityReader(Protocol):
    async def availability(
        self, organization_id: UUID, queue_id: UUID, from_date: date | None, days: int | None
    ) -> QueueAvailability: ...


@dataclass(frozen=True, slots=True)
class SessionDayMetrics:
    service_date: date
    queue_session_id: UUID | None
    session_display_name: str | None
    turns_given: int
    remote_turns_given: int
    on_site_turns_given: int
    called: int
    served: int
    no_show: int
    cancelled: int
    released: int
    first_call_at: datetime | None
    last_call_at: datetime | None
    pace_minutes_median: float | None
    pace_samples: int
    refused: int
    refused_by_reason: dict[str, int]
    # Visitadores médicos called (latest priority «visitor») and the minutes from each one's
    # call to the next call (only gaps of 1 to 90 minutes; the day's last call is unmeasured).
    visitors_called: int = 0
    visitor_minutes: float | None = None


@dataclass(frozen=True, slots=True)
class QueueMetrics:
    queue_id: UUID
    from_date: date
    to_date: date
    days: tuple[SessionDayMetrics, ...]
    refused_future_day: int
    refused_total: int


class QueueMetricsReader(Protocol):
    async def metrics(
        self, organization_id: UUID, queue_id: UUID, from_date: date | None, to_date: date | None
    ) -> QueueMetrics: ...
