"""Closure offers: until when the alternative times stay held (pure, deterministic).

The patient is told «le guardamos esos horarios hasta …». A flat number of hours made
an offer sent at 6:40 p. m. expire at 6:40 a. m.: the patient slept through the whole
hold. The policy:

* the deadline is ``hold_hours`` after the offer (``DEFAULT_HOLD_HOURS`` unless the run
  says otherwise);
* it never falls inside the night, nor in the first ``MORNING_HOURS`` after the night
  ends: then it moves to the night's end plus ``MORNING_HOURS`` (sent in the evening ->
  held until early afternoon of the next day), so the patient always gets waking hours
  of a morning to answer;
* the night is the organization's quiet hours when they are on (Communications owns
  them; the worker composition passes them in), else ``DEFAULT_NIGHT``; it is read on
  the local clock of the appointment's Location.

The caller still shortens the hold of a time that starts before the deadline (a held
time is never kept past its own start).
"""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Usable hours of the morning the patient always gets before a hold runs out.
MORNING_HOURS = timedelta(hours=6)


@dataclass(frozen=True, slots=True)
class Night:
    """Local wall-clock window in which nobody is expected to answer."""

    start: time
    end: time


# The same window as Communications' default quiet hours (21:00-07:00), used when the
# organization turned its quiet hours off or the composition passes none: people sleep
# either way.
DEFAULT_NIGHT = Night(start=time(21, 0), end=time(7, 0))


def hold_deadline(
    *,
    offered_at: datetime,
    hold_hours: int,
    timezone: str,
    night: Night = DEFAULT_NIGHT,
    morning: timedelta = MORNING_HOURS,
    fallback_timezone: str = "UTC",
) -> datetime:
    """The instant (UTC) until which a closure offer's alternatives stay held."""

    if offered_at.utcoffset() is None:
        raise ValueError("offered_at must be timezone-aware")
    raw = offered_at + timedelta(hours=hold_hours)
    if night.start == night.end:
        return raw.astimezone(UTC)
    # An unknown zone falls back to the caller's default (the adapter passes the
    # platform default clock, round-4 audit 2026-12-01).
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo(fallback_timezone)
    local = raw.astimezone(zone)
    crosses_midnight = night.start > night.end
    # The night that began yesterday or the one that begins today can cover ``raw``.
    for days_back in (1, 0):
        begins_on = local.date() - timedelta(days=days_back)
        night_start = datetime.combine(begins_on, night.start, tzinfo=zone)
        ends_on = begins_on + timedelta(days=1) if crosses_midnight else begins_on
        usable_from = datetime.combine(ends_on, night.end, tzinfo=zone) + morning
        if night_start <= local < usable_from:
            return usable_from.astimezone(UTC)
    return raw.astimezone(UTC)
