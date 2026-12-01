"""Quiet hours for patient-facing notices: pure, deterministic dispatch-time rules.

An organization's quiet window is a local wall-clock interval (default 21:00-07:00,
crossing midnight) interpreted in the task's IANA timezone. A dispatch that would send
inside the window is moved to the window's end, subject to the purpose rule:

* ``ALWAYS_SHIFT_PURPOSES`` (follow-up recall, business change / cancellation notices)
  are always moved;
* ``EXPIRE_PURPOSES`` (the same-day «no vino» offers and the waitlist offer, audit
  2026-12-01) are never sent inside the window: the send is dropped
  (``expired_in_quiet_hours``) instead of moved or kept;
* every other patient purpose is moved only when the window end is still strictly
  before both the task's ``expires_at`` and the appointment start; otherwise it is sent
  at its original time (a late reminder is worse than one at night) and the decision is
  recorded as ``kept_for_deadline``.

Anti-ban spreading: a deferred send is released at the window end plus a deterministic
per-task offset in ``[0, QUIET_HOURS_RELEASE_SPREAD]`` (``send_spreading``), so the
night's notices do not all leave the organization's number at 07:00:00. When the spread
instant would reach ``expires_at`` or the appointment start, the window end itself is
used (the rules above are unchanged).

DST: local wall-clock instants are resolved with ``fold=0``; a window end that falls
in a spring-forward gap therefore resolves to the instant just after the gap.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from request_engine.modules.communications.domain.purpose_catalog import (
    ALWAYS_SHIFT_PURPOSE_KEYS,
    CATALOG_PURPOSE_KEYS,
    EXPIRE_IN_QUIET_HOURS_PURPOSE_KEYS,
)
from request_engine.modules.communications.domain.send_spreading import (
    QUIET_HOURS_RELEASE_SPREAD,
    spread_later,
)

DEFAULT_QUIET_START = time(21, 0)
DEFAULT_QUIET_END = time(7, 0)

# Both read from the notification purpose catalog (``quiet_hours`` field).
ALWAYS_SHIFT_PURPOSES = ALWAYS_SHIFT_PURPOSE_KEYS
EXPIRE_PURPOSES = EXPIRE_IN_QUIET_HOURS_PURPOSE_KEYS
# Patient-facing purposes = every catalog purpose.
PATIENT_PURPOSES = CATALOG_PURPOSE_KEYS


class QuietHoursDecision(StrEnum):
    DEFERRED = "deferred_to_window_end"
    KEPT_FOR_DEADLINE = "kept_for_deadline"
    EXPIRED = "expired_in_quiet_hours"


@dataclass(frozen=True, slots=True)
class QuietWindow:
    start: time
    end: time

    def __post_init__(self) -> None:
        if self.start == self.end:
            raise ValueError("quiet window start and end must differ")
        if self.start.tzinfo is not None or self.end.tzinfo is not None:
            raise ValueError("quiet window times are local wall-clock times")


@dataclass(frozen=True, slots=True)
class QuietHoursOutcome:
    decision: QuietHoursDecision
    # When to send: the spread release instant (deferred) or ``now`` (kept / expired:
    # never sent).
    dispatch_at: datetime
    # End of the quiet window ``now`` falls in.
    window_end: datetime


def valid_timezone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def window_end_if_inside(now: datetime, window: QuietWindow, timezone: str) -> datetime | None:
    """The instant the window ends when ``now`` is inside it, else None."""

    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    zone = ZoneInfo(timezone)
    local = now.astimezone(zone)
    clock = local.time().replace(tzinfo=None)
    crosses_midnight = window.start > window.end
    if crosses_midnight:
        inside = clock >= window.start or clock < window.end
    else:
        inside = window.start <= clock < window.end
    if not inside:
        return None
    end_date = local.date()
    if clock >= window.end:
        end_date = end_date + timedelta(days=1)
    end_local = datetime.combine(end_date, window.end, tzinfo=zone)
    return end_local.astimezone(UTC)


def decide_quiet_hours(
    *,
    task_id: UUID,
    purpose: str,
    now: datetime,
    window: QuietWindow,
    timezone: str,
    expires_at: datetime | None,
    appointment_start: datetime | None,
) -> QuietHoursOutcome | None:
    """None when quiet hours do not apply (not a patient purpose, or outside the window)."""

    if purpose not in PATIENT_PURPOSES:
        return None
    window_end = window_end_if_inside(now, window, timezone)
    if window_end is None:
        return None
    if purpose in EXPIRE_PURPOSES:
        return QuietHoursOutcome(QuietHoursDecision.EXPIRED, now, window_end)
    deadlines = [value for value in (expires_at, appointment_start) if value is not None]
    if purpose in ALWAYS_SHIFT_PURPOSES or all(window_end < deadline for deadline in deadlines):
        release_at = spread_later(
            window_end, task_id, QUIET_HOURS_RELEASE_SPREAD, deadlines=deadlines
        )
        return QuietHoursOutcome(QuietHoursDecision.DEFERRED, release_at, window_end)
    return QuietHoursOutcome(QuietHoursDecision.KEPT_FOR_DEADLINE, now, window_end)
