"""Sessions (tandas) of a service queue (ADR 0030, F2).

A Dominican doctor's office works by sessions: «la tanda de la mañana desde las 8, la de
la tarde desde las 2». A session is configuration of one queue: ISO weekdays, a local
start, an optional end, an optional cap of turns and an optional local time from which
remote turns for it are given. A turn belongs to (queue, day, session) and its number
restarts per session (the secretary's notebook per session). A queue without sessions
works as before: the whole day is one notebook.

Rules (pure; the adapters apply them under the service-queue row lock):

* two active sessions that share a weekday must start at different times, and when the
  earlier one has an end it must not pass the later one's start. A session without an
  end lasts until the next session of that day starts (or the end of the day);
* the session of an arrival in the room is the latest session of the day that already
  started (before the first start: the first session);
* a remote turn for today goes to the first session of the day that has not ended yet
  (the current one, else the next one). Once every session of the day ended, no remote
  turn is given for today.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, time
from uuid import UUID

MAX_SESSION_NAME = 60
MAX_SESSION_CAP = 1000
END_OF_DAY = time(23, 59, 59, 999999)


@dataclass(frozen=True, slots=True)
class QueueSession:
    id: UUID
    queue_id: UUID
    display_name: str
    iso_weekdays: tuple[int, ...]
    starts_at: time
    ends_at: time | None
    turn_cap: int | None
    remote_opens_at: time | None
    active: bool
    revision: int

    def runs_on(self, day: date) -> bool:
        return self.active and day.isoweekday() in self.iso_weekdays


class SessionShapeInvalid(ValueError):
    """A session definition that cannot be stored; ``reason`` is a closed code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def validate_session_shape(
    *,
    display_name: str,
    iso_weekdays: Sequence[int],
    starts_at: time,
    ends_at: time | None,
    turn_cap: int | None,
    remote_opens_at: time | None,
) -> tuple[int, ...]:
    """Return the normalized weekdays (sorted) or raise ``SessionShapeInvalid``."""

    if display_name != display_name.strip() or not 1 <= len(display_name) <= MAX_SESSION_NAME:
        raise SessionShapeInvalid("display_name_invalid")
    if not iso_weekdays or any(day < 1 or day > 7 for day in iso_weekdays):
        raise SessionShapeInvalid("weekdays_invalid")
    if len(set(iso_weekdays)) != len(iso_weekdays):
        raise SessionShapeInvalid("weekdays_repeated")
    if ends_at is not None and ends_at <= starts_at:
        raise SessionShapeInvalid("ends_before_start")
    if turn_cap is not None and not 1 <= turn_cap <= MAX_SESSION_CAP:
        raise SessionShapeInvalid("turn_cap_invalid")
    if remote_opens_at is not None and ends_at is not None and remote_opens_at >= ends_at:
        raise SessionShapeInvalid("remote_opens_after_end")
    return tuple(sorted(iso_weekdays))


def overlapping_session(
    *,
    iso_weekdays: Iterable[int],
    starts_at: time,
    ends_at: time | None,
    others: Iterable[QueueSession],
) -> QueueSession | None:
    """The first active session that shares a weekday and overlaps this window."""

    days = set(iso_weekdays)
    for other in others:
        if not other.active or not days.intersection(other.iso_weekdays):
            continue
        if other.starts_at == starts_at:
            return other
        earlier_end, later_start = (
            (ends_at, other.starts_at)
            if starts_at < other.starts_at
            else (other.ends_at, starts_at)
        )
        if earlier_end is not None and earlier_end > later_start:
            return other
    return None


def sessions_on(sessions: Iterable[QueueSession], day: date) -> tuple[QueueSession, ...]:
    """The active sessions that run on ``day``, by start."""

    return tuple(
        sorted((item for item in sessions if item.runs_on(day)), key=lambda item: item.starts_at)
    )


def effective_end(day_sessions: Sequence[QueueSession], session: QueueSession) -> time:
    """Its end, else the next session's start, else the end of the day."""

    if session.ends_at is not None:
        return session.ends_at
    later = [item.starts_at for item in day_sessions if item.starts_at > session.starts_at]
    return min(later) if later else END_OF_DAY


def session_for_arrival(
    day_sessions: Sequence[QueueSession], local_time: time
) -> QueueSession | None:
    """Somebody in the room now: the latest session that already started, else the first."""

    if not day_sessions:
        return None
    started = [item for item in day_sessions if item.starts_at <= local_time]
    return started[-1] if started else day_sessions[0]


def session_for_remote_today(
    day_sessions: Sequence[QueueSession], local_time: time
) -> QueueSession | None:
    """A remote turn for today: the first session that has not ended yet."""

    for item in day_sessions:
        if effective_end(day_sessions, item) > local_time:
            return item
    return None


def session_ended(
    day_sessions: Sequence[QueueSession], session: QueueSession, local_time: time
) -> bool:
    return effective_end(day_sessions, session) <= local_time
