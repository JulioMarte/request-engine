"""Errors of sessions, later-day turns, delays and metrics (ADR 0030)."""

from datetime import date
from uuid import UUID

from request_engine.modules.queue.application.errors import QueueError


class QueueSessionNotFound(QueueError):
    def __init__(self, queue_id: UUID, session_id: UUID) -> None:
        super().__init__(f"session {session_id} of queue {queue_id} was not found")
        self.queue_id = queue_id
        self.session_id = session_id


class QueueSessionInvalid(QueueError):
    """A session definition that cannot be stored (closed ``reason``)."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"the session definition is invalid: {reason}")
        self.reason = reason


class QueueSessionOverlap(QueueError):
    def __init__(self, other_session_id: UUID, other_name: str) -> None:
        super().__init__(f"the session overlaps the active session {other_name}")
        self.other_session_id = other_session_id
        self.other_name = other_name


class QueueSessionNameTaken(QueueError):
    def __init__(self, display_name: str) -> None:
        super().__init__(f"an active session of this queue is already called {display_name}")
        self.display_name = display_name


class QueueSessionRevisionConflict(QueueError):
    def __init__(self, session_id: UUID, expected: int, actual: int) -> None:
        super().__init__(f"session {session_id} changed since it was read")
        self.session_id = session_id
        self.expected = expected
        self.actual = actual


class QueueSessionHasFutureTurns(QueueError):
    """Removing a session (or one of its weekdays) would orphan active turns."""

    def __init__(self, session_id: UUID, active_turns: int, first_date: date) -> None:
        super().__init__(f"session {session_id} still has {active_turns} active turns")
        self.session_id = session_id
        self.active_turns = active_turns
        self.first_date = first_date


class QueueSessionRequired(QueueError):
    """The day has several sessions and the caller must say which one."""

    def __init__(self, queue_id: UUID, service_date: date, sessions: tuple[dict[str, object], ...]):
        super().__init__(f"queue {queue_id} has several sessions on {service_date}")
        self.queue_id = queue_id
        self.service_date = service_date
        self.sessions = sessions


class QueueDelayInvalid(QueueError):
    """A reported start that cannot be recorded (closed ``reason``)."""

    REASONS = frozenset({"past_day", "beyond_horizon", "session_not_on_day", "reason_invalid"})

    def __init__(self, reason: str) -> None:
        if reason not in self.REASONS:
            raise ValueError(f"unknown delay reason {reason}")
        super().__init__(f"the reported start cannot be recorded: {reason}")
        self.reason = reason


class QueueDayRangeInvalid(QueueError):
    """A read window that is empty, reversed or longer than allowed."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"the requested day range is invalid: {reason}")
        self.reason = reason
