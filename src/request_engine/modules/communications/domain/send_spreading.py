"""Deterministic spreading of automated patient sends in time (anti-ban).

Organizations link their own WhatsApp number through WAHA. A burst of identical
automated messages from one number at the same second (every notice released at the
quiet-window end, a closed day notifying all its patients at once, reminders on slot
boundaries) looks like spam to the provider and risks the number being banned. Each
automated patient notice therefore dispatches at a small, deterministic offset from its
planned instant.

These windows are NOT limits on model calls or provider timeouts; they only decide the
dispatch instant (``scheduled_actions.execute_at``) of automated notices.

The offset is derived from a SHA-256 of the CommunicationTask id, never random: a
replay, a retried transaction or a second worker computes the same instant, and the
dispatch dedupe keys stay stable. Offsets are whole seconds in ``[0, window]``.
"""

import hashlib
from collections.abc import Iterable
from datetime import datetime, timedelta
from uuid import UUID

# Release of a send deferred by quiet hours: window end + [0, 45 min].
QUIET_HOURS_RELEASE_SPREAD = timedelta(minutes=45)
# ``reservation_changed.day_closed`` notices of one closure: creation + [0, 20 min].
DAY_CLOSED_SPREAD = timedelta(minutes=20)
# ``follow_up_due`` recall: due instant + [0, 60 min].
FOLLOW_UP_SPREAD = timedelta(minutes=60)
# Appointment reminders / attendance confirmation requests: planned - [0, 15 min],
# never later than planned and never before the task was created.
REMINDER_EARLY_SPREAD = timedelta(minutes=15)
# Individual business reschedule / cancellation notices are urgent: + [0, 2 min].
BUSINESS_CHANGE_SPREAD = timedelta(minutes=2)

_SALT = b"request-engine:communications:send-spread:v1:"


def spread_offset(task_id: UUID, window: timedelta) -> timedelta:
    """Stable offset in ``[0, window]`` (whole seconds) for one task."""

    seconds = int(window.total_seconds())
    if seconds < 0:
        raise ValueError("spread window must not be negative")
    digest = hashlib.sha256(_SALT + task_id.bytes).digest()
    return timedelta(seconds=int.from_bytes(digest[:8], "big") % (seconds + 1))


def spread_later(
    planned: datetime,
    task_id: UUID,
    window: timedelta,
    *,
    deadlines: Iterable[datetime | None] = (),
) -> datetime:
    """``planned`` + offset, unless that is not strictly before every deadline.

    When the spread instant would reach the task's ``expires_at`` or the appointment
    start, the planned instant is kept unchanged (the existing rules then apply).
    """

    candidate = planned + spread_offset(task_id, window)
    if all(candidate < deadline for deadline in deadlines if deadline is not None):
        return candidate
    return planned


def spread_earlier(
    planned: datetime, task_id: UUID, window: timedelta, *, not_before: datetime
) -> datetime:
    """``planned`` - offset, never earlier than ``not_before`` (and never later than
    ``planned``)."""

    if not_before >= planned:
        return planned
    return max(planned - spread_offset(task_id, window), not_before)
