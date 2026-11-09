"""Quiet-hours dispatch rules (pure domain).

Plausible defects: a window that crosses midnight treated as empty; the window end
computed on the wrong local day; a reminder shifted past the appointment start or
past its expiry; a follow-up recall sent at night; DST shifting the end by an hour
in the wrong direction; non-patient purposes affected.
"""

from datetime import UTC, datetime, time, timedelta

import pytest

from request_engine.modules.communications.domain.quiet_hours import (
    QuietHoursDecision,
    QuietWindow,
    decide_quiet_hours,
    window_end_if_inside,
)

SD = "America/Santo_Domingo"  # UTC-4, no DST
NY = "America/New_York"
DEFAULT = QuietWindow(time(21, 0), time(7, 0))


def _sd(day: int, hour: int, minute: int = 0) -> datetime:
    # Local Santo Domingo wall clock on 2030-01-<day> expressed in UTC (+4h).
    return datetime(2030, 1, day, hour, minute, tzinfo=UTC) + timedelta(hours=4)


def test_window_crossing_midnight_ends_next_local_morning() -> None:
    assert window_end_if_inside(_sd(7, 22, 30), DEFAULT, SD) == _sd(8, 7)
    assert window_end_if_inside(_sd(8, 2), DEFAULT, SD) == _sd(8, 7)
    assert window_end_if_inside(_sd(8, 21), DEFAULT, SD) == _sd(9, 7)  # start inclusive
    assert window_end_if_inside(_sd(8, 7), DEFAULT, SD) is None  # end exclusive
    assert window_end_if_inside(_sd(8, 12), DEFAULT, SD) is None


def test_daytime_window_does_not_wrap() -> None:
    lunch = QuietWindow(time(13, 0), time(15, 0))
    assert window_end_if_inside(_sd(8, 14), lunch, SD) == _sd(8, 15)
    assert window_end_if_inside(_sd(8, 22), lunch, SD) is None


def test_dst_spring_forward_uses_local_wall_clock() -> None:
    # 2030-03-10 is the US spring-forward night: 07:00 local is UTC-4 (EDT).
    night = datetime(2030, 3, 10, 5, 0, tzinfo=UTC)  # 00:00 EST
    assert window_end_if_inside(night, DEFAULT, NY) == datetime(2030, 3, 10, 11, 0, tzinfo=UTC)


def test_always_shift_purposes_move_even_past_their_deadlines() -> None:
    for purpose in ("follow_up_due", "reservation_changed", "reservation_cancelled"):
        outcome = decide_quiet_hours(
            purpose=purpose,
            now=_sd(7, 23),
            window=DEFAULT,
            timezone=SD,
            expires_at=_sd(8, 6),
            appointment_start=_sd(8, 6),
        )
        assert outcome is not None
        assert outcome.decision is QuietHoursDecision.DEFERRED
        assert outcome.dispatch_at == _sd(8, 7)


@pytest.mark.parametrize(
    ("appointment_start", "expires_at", "expected"),
    [
        (_sd(8, 9), _sd(8, 9), QuietHoursDecision.DEFERRED),
        (_sd(8, 7), _sd(8, 7), QuietHoursDecision.KEPT_FOR_DEADLINE),  # not strictly before
        (_sd(8, 6, 30), _sd(8, 9), QuietHoursDecision.KEPT_FOR_DEADLINE),
        (_sd(8, 9), _sd(8, 6, 30), QuietHoursDecision.KEPT_FOR_DEADLINE),
        (None, None, QuietHoursDecision.DEFERRED),
    ],
)
def test_reminder_shifts_only_when_still_before_start_and_expiry(
    appointment_start: datetime | None,
    expires_at: datetime | None,
    expected: QuietHoursDecision,
) -> None:
    now = _sd(7, 23)
    outcome = decide_quiet_hours(
        purpose="appointment_reminder",
        now=now,
        window=DEFAULT,
        timezone=SD,
        expires_at=expires_at,
        appointment_start=appointment_start,
    )
    assert outcome is not None
    assert outcome.decision is expected
    assert outcome.dispatch_at == (_sd(8, 7) if expected is QuietHoursDecision.DEFERRED else now)


def test_outside_window_and_non_patient_purposes_are_untouched() -> None:
    for purpose, now in (("appointment_reminder", _sd(8, 10)), ("medication_reminder", _sd(7, 23))):
        outcome = decide_quiet_hours(
            purpose=purpose,
            now=now,
            window=DEFAULT,
            timezone=SD,
            expires_at=None,
            appointment_start=None,
        )
        assert outcome is None


def test_degenerate_window_is_rejected() -> None:
    with pytest.raises(ValueError):
        QuietWindow(time(7, 0), time(7, 0))
