"""Caller filters on appointment slot starts, evaluated in the location's timezone.

A slot matches when its start, converted to the timezone of the Location it would be
booked at, falls on one of ``weekdays`` (ISO 1 = Monday .. 7 = Sunday) and at a local
wall-clock time in ``[local_time_from, local_time_to)``. Missing parts do not filter.
The filter only narrows which bookable options are returned; it never changes
availability, terms or booking rules.
"""

from dataclasses import dataclass
from datetime import datetime, time
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class SlotStartFilter:
    weekdays: frozenset[int] = frozenset()
    local_time_from: time | None = None
    local_time_to: time | None = None

    def __post_init__(self) -> None:
        if any(day < 1 or day > 7 for day in self.weekdays):
            raise ValueError("weekdays must be ISO weekdays between 1 and 7")
        for value in (self.local_time_from, self.local_time_to):
            if value is not None and (
                value.tzinfo is not None or value.second or value.microsecond
            ):
                raise ValueError("local times must be naive HH:MM values")
        if (
            self.local_time_from is not None
            and self.local_time_to is not None
            and self.local_time_from >= self.local_time_to
        ):
            raise ValueError("local_time_from must be before local_time_to")

    @property
    def active(self) -> bool:
        return (
            bool(self.weekdays)
            or self.local_time_from is not None
            or (self.local_time_to is not None)
        )

    def matches(self, start_at: datetime, timezone: str) -> bool:
        local = start_at.astimezone(ZoneInfo(timezone))
        if self.weekdays and local.isoweekday() not in self.weekdays:
            return False
        wall = local.time().replace(tzinfo=None)
        if self.local_time_from is not None and wall < self.local_time_from:
            return False
        return self.local_time_to is None or wall < self.local_time_to
