"""Anti-ban spreading of automated patient sends (pure domain).

Protected guarantee: INV-SEND-SPREAD-001.
Plausible defects: a random (non-replayable) offset; an offset outside its window; a
"later" spread that reaches the appointment start / expiry; a reminder spread that
sends late or before the task existed; every task getting the same offset (no spread).
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from request_engine.modules.communications.domain.send_spreading import (
    BUSINESS_CHANGE_SPREAD,
    DAY_CLOSED_SPREAD,
    FOLLOW_UP_SPREAD,
    QUIET_HOURS_RELEASE_SPREAD,
    REMINDER_EARLY_SPREAD,
    spread_earlier,
    spread_later,
    spread_offset,
)

PLANNED = datetime(2030, 1, 8, 11, 0, tzinfo=UTC)
TASKS = [uuid4() for _ in range(200)]


def test_windows_are_the_documented_anti_ban_windows() -> None:
    assert timedelta(minutes=45) == QUIET_HOURS_RELEASE_SPREAD
    assert timedelta(minutes=20) == DAY_CLOSED_SPREAD
    assert timedelta(minutes=60) == FOLLOW_UP_SPREAD
    assert timedelta(minutes=15) == REMINDER_EARLY_SPREAD
    assert timedelta(minutes=2) == BUSINESS_CHANGE_SPREAD


@pytest.mark.parametrize(
    "window",
    [
        QUIET_HOURS_RELEASE_SPREAD,
        DAY_CLOSED_SPREAD,
        FOLLOW_UP_SPREAD,
        REMINDER_EARLY_SPREAD,
        BUSINESS_CHANGE_SPREAD,
    ],
)
def test_offsets_are_bounded_spread_and_deterministic(window: timedelta) -> None:
    offsets = [spread_offset(task, window) for task in TASKS]
    assert all(timedelta(0) <= offset <= window for offset in offsets)
    assert all(offset.microseconds == 0 for offset in offsets)
    # 200 tasks over >= 121 possible seconds: far from one burst instant.
    assert len(set(offsets)) > min(60, int(window.total_seconds()) // 2)
    assert [spread_offset(UUID(str(task)), window) for task in TASKS] == offsets


def test_spread_later_never_reaches_a_deadline() -> None:
    deadline = PLANNED + timedelta(minutes=5)
    for task in TASKS:
        at = spread_later(PLANNED, task, FOLLOW_UP_SPREAD, deadlines=(deadline, None))
        assert PLANNED <= at < deadline
        unbounded = spread_later(PLANNED, task, FOLLOW_UP_SPREAD)
        assert PLANNED <= unbounded <= PLANNED + FOLLOW_UP_SPREAD
        # When the spread instant does not fit, the planned instant is kept exactly.
        assert at == (unbounded if unbounded < deadline else PLANNED)


def test_spread_earlier_is_never_late_and_never_before_creation() -> None:
    created = PLANNED - timedelta(minutes=4)
    for task in TASKS:
        roomy = spread_earlier(
            PLANNED, task, REMINDER_EARLY_SPREAD, not_before=PLANNED - timedelta(days=1)
        )
        assert PLANNED - REMINDER_EARLY_SPREAD <= roomy <= PLANNED
        tight = spread_earlier(PLANNED, task, REMINDER_EARLY_SPREAD, not_before=created)
        assert created <= tight <= PLANNED
    assert spread_earlier(PLANNED, TASKS[0], REMINDER_EARLY_SPREAD, not_before=PLANNED) == PLANNED
