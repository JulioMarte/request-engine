"""Quiet-hours dispatch rules (pure domain).

Plausible defects: a window that crosses midnight treated as empty; the window end
computed on the wrong local day; a reminder shifted past the appointment start or
past its expiry; a follow-up recall sent at night; DST shifting the end by an hour
in the wrong direction; non-patient purposes affected; the anti-ban release spread
pushing a deferred send past its deadline, outside its 45-minute window, or not being
applied at all.
"""

from datetime import UTC, datetime, time, timedelta
from uuid import UUID, uuid4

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
SPREAD = timedelta(minutes=45)
TASK = UUID("00000000-0000-4000-8000-000000000001")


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
            task_id=TASK,
            purpose=purpose,
            now=_sd(7, 23),
            window=DEFAULT,
            timezone=SD,
            expires_at=_sd(8, 6),
            appointment_start=_sd(8, 6),
        )
        assert outcome is not None
        assert outcome.decision is QuietHoursDecision.DEFERRED
        assert outcome.window_end == _sd(8, 7)
        # The spread instant would pass the deadline: the window end itself is kept.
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
        task_id=TASK,
        purpose="appointment_reminder",
        now=now,
        window=DEFAULT,
        timezone=SD,
        expires_at=expires_at,
        appointment_start=appointment_start,
    )
    assert outcome is not None
    assert outcome.decision is expected
    assert outcome.window_end == _sd(8, 7)
    if expected is QuietHoursDecision.DEFERRED:
        assert _sd(8, 7) <= outcome.dispatch_at <= _sd(8, 7) + SPREAD
        for deadline in (appointment_start, expires_at):
            assert deadline is None or outcome.dispatch_at < deadline
    else:
        assert outcome.dispatch_at == now


def test_release_is_spread_per_task_and_stable() -> None:
    def release(task_id: UUID) -> datetime:
        outcome = decide_quiet_hours(
            task_id=task_id,
            purpose="reservation_changed",
            now=_sd(7, 23),
            window=DEFAULT,
            timezone=SD,
            expires_at=_sd(9, 9),
            appointment_start=_sd(9, 9),
        )
        assert outcome is not None
        return outcome.dispatch_at

    tasks = [uuid4() for _ in range(40)]
    instants = [release(task) for task in tasks]
    assert all(_sd(8, 7) <= at <= _sd(8, 7) + SPREAD for at in instants)
    assert len(set(instants)) > 30  # not a burst at 07:00:00
    assert [release(task) for task in tasks] == instants  # replay picks the same instant


def test_release_spread_never_reaches_a_near_deadline() -> None:
    # Appointment at 07:10: the spread may only use what fits strictly before it.
    for _ in range(40):
        outcome = decide_quiet_hours(
            task_id=uuid4(),
            purpose="appointment_reminder",
            now=_sd(7, 23),
            window=DEFAULT,
            timezone=SD,
            expires_at=_sd(8, 7, 10),
            appointment_start=_sd(8, 7, 10),
        )
        assert outcome is not None
        assert outcome.decision is QuietHoursDecision.DEFERRED
        assert _sd(8, 7) <= outcome.dispatch_at < _sd(8, 7, 10)


def test_outside_window_and_non_patient_purposes_are_untouched() -> None:
    for purpose, now in (("appointment_reminder", _sd(8, 10)), ("medication_reminder", _sd(7, 23))):
        outcome = decide_quiet_hours(
            task_id=TASK,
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


@pytest.mark.parametrize("purpose", ["queue_turn_no_show", "appointment_no_show"])
def test_no_show_offer_marked_at_night_is_dropped_never_sent(purpose: str) -> None:
    """Audit 2026-12-01: a «no vino» marked at 22:00 expires at local midnight, before the
    window end; the old ``shift`` rule kept it and sent it at 22:00. Defect: any outcome
    other than ``EXPIRED`` (sent now, or moved to the next morning, a day late)."""

    midnight = _sd(8, 0)
    outcome = decide_quiet_hours(
        task_id=TASK,
        purpose=purpose,
        now=_sd(7, 22),
        window=DEFAULT,
        timezone=SD,
        expires_at=midnight,
        appointment_start=_sd(7, 20),
    )
    assert outcome is not None
    assert outcome.decision is QuietHoursDecision.EXPIRED
    assert outcome.window_end == _sd(8, 7)
    # Before the window it goes as usual.
    assert (
        decide_quiet_hours(
            task_id=TASK,
            purpose=purpose,
            now=_sd(7, 20, 30),
            window=DEFAULT,
            timezone=SD,
            expires_at=midnight,
            appointment_start=_sd(7, 20),
        )
        is None
    )


def test_waitlist_offer_is_dropped_inside_the_window_even_with_a_far_deadline() -> None:
    """A waitlist offer whose send slipped into the window (late dispatch or retry) is
    dropped, never sent at night and never shifted past the 30 minutes it holds."""

    outcome = decide_quiet_hours(
        task_id=TASK,
        purpose="slot_offer_available",
        now=_sd(7, 21, 5),
        window=DEFAULT,
        timezone=SD,
        expires_at=_sd(7, 21, 30),
        appointment_start=_sd(9, 10),
    )
    assert outcome is not None and outcome.decision is QuietHoursDecision.EXPIRED
