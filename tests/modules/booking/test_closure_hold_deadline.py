"""Closure offers: the hold deadline gives the patient waking hours (INV-CLOSURE-OFFER-001).

Protected risk: «le guardamos esos horarios hasta el martes a las 6:40 a. m.» for an
offer sent at 6:40 p. m. (simulated week 2026-11): the whole hold ran while the patient
slept, the times went back to the pool before breakfast and were offered to the next
patient.

Plausible defects that must turn this red: the flat ``hold_hours`` returned unchanged; a
deadline moved only to the end of the night (07:00, still no usable morning); the night
read in UTC instead of the Location's clock; a daytime deadline moved although it never
touched the night; an organization's own quiet hours ignored.

Oracle: wall-clock instants written by hand for America/Santo_Domingo (UTC-4, no DST).
"""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from request_engine.modules.booking.domain.closure_hold_deadline import (
    DEFAULT_NIGHT,
    Night,
    hold_deadline,
)

pytestmark = [pytest.mark.unit]

TZ = "America/Santo_Domingo"


def _local(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2030, 12, day, hour, minute, tzinfo=ZoneInfo(TZ))


@pytest.mark.parametrize(
    ("offered", "expected"),
    [
        # The finding: Monday 6:40 p. m. + 12 h = 6:40 a. m. -> Tuesday 1:00 p. m.
        (_local(2, 18, 40), _local(3, 13, 0)),
        # Sent mid-morning: + 12 h lands at 10 p. m. -> next day 1:00 p. m.
        (_local(2, 10, 0), _local(3, 13, 0)),
        # Lands after the night but in the first morning hours (8:30 a. m.).
        (_local(2, 20, 30), _local(3, 13, 0)),
        # Lands exactly when the usable morning is over: kept.
        (_local(2, 1, 0), _local(2, 13, 0)),
        # A daytime deadline that never touches the night is the flat one.
        (_local(2, 7, 30), _local(2, 19, 30)),
        (_local(2, 8, 59), _local(2, 20, 59)),
    ],
)
def test_the_deadline_never_falls_at_night_nor_in_the_first_morning_hours(
    offered: datetime, expected: datetime
) -> None:
    result = hold_deadline(offered_at=offered, hold_hours=12, timezone=TZ)
    assert result == expected
    assert result.tzinfo is UTC
    local = result.astimezone(ZoneInfo(TZ)).time()
    assert time(13, 0) <= local < time(21, 0)
    assert result >= offered + timedelta(hours=12)


def test_the_night_is_read_on_the_location_clock_not_in_utc() -> None:
    # 22:40 UTC is 6:40 p. m. in Santo Domingo; + 12 h is 10:40 UTC, a fine daytime hour
    # in UTC but 6:40 a. m. for the patient.
    offered = datetime(2030, 12, 2, 22, 40, tzinfo=UTC)
    assert hold_deadline(offered_at=offered, hold_hours=12, timezone=TZ) == datetime(
        2030, 12, 3, 17, 0, tzinfo=UTC
    )
    # An office that lives on UTC gets its own morning: 1:00 p. m. UTC, four hours earlier.
    assert hold_deadline(offered_at=offered, hold_hours=12, timezone="UTC") == datetime(
        2030, 12, 3, 13, 0, tzinfo=UTC
    )


def test_the_organization_own_quiet_hours_are_the_night() -> None:
    # Quiet from 8 p. m. to 8 a. m.: a deadline at 8:30 p. m. moves to 2:00 p. m.
    late_office = Night(start=time(20, 0), end=time(8, 0))
    offered = _local(2, 8, 30)
    assert hold_deadline(offered_at=offered, hold_hours=12, timezone=TZ) == _local(2, 20, 30)
    assert hold_deadline(
        offered_at=offered, hold_hours=12, timezone=TZ, night=late_office
    ) == _local(3, 14, 0)
    # A night that does not cross midnight (1 a. m. to 6 a. m.).
    short_night = Night(start=time(1, 0), end=time(6, 0))
    assert hold_deadline(
        offered_at=_local(2, 14, 0), hold_hours=12, timezone=TZ, night=short_night
    ) == _local(3, 12, 0)
    assert hold_deadline(
        offered_at=_local(2, 10, 0), hold_hours=12, timezone=TZ, night=short_night
    ) == _local(2, 22, 0)


def test_longer_holds_follow_the_same_rule_and_the_default_night_is_21_to_7() -> None:
    assert (DEFAULT_NIGHT.start, DEFAULT_NIGHT.end) == (time(21, 0), time(7, 0))
    # 24 h from 11 p. m. lands at 11 p. m.: next usable instant is 1 p. m. the day after.
    assert hold_deadline(offered_at=_local(2, 23, 0), hold_hours=24, timezone=TZ) == _local(
        4, 13, 0
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        hold_deadline(offered_at=datetime(2030, 12, 2, 18, 40), hold_hours=12, timezone=TZ)
