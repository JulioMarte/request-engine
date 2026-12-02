"""Estimator v2 (design ``fila`` §3.3): honest ranges from the call pace.

Protected risk: the client is told a time that is too early (they arrive and wait
anyway) or a range so narrow that it is usually wrong; an estimate that ignores the
configured duration on a new queue, or keeps trusting it after real data exists.

Plausible defects that must turn this red: shrinkage weights swapped (a new queue
ignores its configured duration, a busy queue ignores its data); the cold-start range
not widened; the range skewed early instead of late; a recommended arrival after the
earliest call; a remote-heavy line counted as if every remote turn will come; and a
seeded simulated day (30 patients, lognormal durations) with fewer than 80 % of the
calls inside the range given to each waiting patient.

Oracle: closed-form expectations and an independent discrete-event simulation; the
production helpers are only the subject under test.
"""

import math
import random
from datetime import UTC, datetime, timedelta

import pytest

from request_engine.modules.queue.domain.turn_estimate import (
    GENERAL_AVERAGE_MINUTES,
    DayInputs,
    PaceInputs,
    estimate_range,
    later_session_floor,
    learn_pace,
    remote_no_show_rate,
)

pytestmark = [pytest.mark.unit]

NOW = datetime(2030, 1, 9, 13, 2, tzinfo=UTC)


def _day(first_call: datetime | None = NOW, last_call: datetime | None = NOW) -> DayInputs:
    return DayInputs(
        now=NOW,
        opening_today=NOW.replace(hour=12, minute=0),
        first_call_today=first_call,
        last_call_today=last_call,
        usual_lateness=None,
    )


def test_cold_start_uses_the_configured_duration_and_says_so() -> None:
    pace = learn_pace(PaceInputs(deltas_seconds=(), configured_minutes=20))
    assert pace is not None
    assert pace.basis == "configured_duration"
    assert pace.sample_count == 0
    assert pace.mu == timedelta(minutes=23)  # 20 min * 1.15


def test_nothing_known_starts_from_the_general_average_and_learns_from_the_first_call() -> None:
    # Owner decision 2026-11-17: a new queue (no configured duration, no history) gives a
    # wide range from a general average instead of only «N ahead» until 8 calls.
    empty = learn_pace(PaceInputs(deltas_seconds=(), configured_minutes=None))
    assert empty is not None
    assert empty.basis == "general_average"
    assert empty.mu == timedelta(minutes=GENERAL_AVERAGE_MINUTES)
    # The queue's own calls pull it from the first one: 4 calls of 6 minutes → one third.
    fast = learn_pace(PaceInputs(deltas_seconds=(360.0,) * 4, configured_minutes=None))
    assert fast is not None and fast.basis == "general_average"
    assert fast.mu == timedelta(seconds=(4 * 360 + 8 * GENERAL_AVERAGE_MINUTES * 60) / 12)
    seven = learn_pace(PaceInputs(deltas_seconds=(600.0,) * 7, configured_minutes=None))
    assert seven is not None and seven.basis == "general_average"
    eight = learn_pace(PaceInputs(deltas_seconds=(600.0,) * 8, configured_minutes=None))
    assert eight is not None and eight.basis == "learned"


def test_general_average_range_is_cold_and_at_least_forty_percent_wide() -> None:
    pace = learn_pace(PaceInputs(deltas_seconds=(), configured_minutes=None))
    assert pace is not None
    first = NOW.replace(hour=12, minute=0)
    result = estimate_range(
        pace=pace,
        day=_day(first, first),
        on_site_ahead=10,
        remote_ahead=0,
        p_remote_no_show=0.0,
        ahead_present_target=2,
    )
    # The last call was an hour ago: the visit in course is already over, the cursor is now.
    wait = timedelta(minutes=GENERAL_AVERAGE_MINUTES) * 10
    assert result.state == "cold_start"
    assert result.earliest_at <= NOW + wait * 0.6 + timedelta(minutes=5)
    assert result.latest_at >= NOW + wait * 1.4 - timedelta(minutes=5)


@pytest.mark.parametrize(
    ("n", "expected_minutes"),
    [
        (0, 23.0),  # prior only
        (8, (8 * 10 + 8 * 23) / 16),  # half and half
        (50, (50 * 10 + 8 * 23) / 58),  # data dominates
    ],
)
def test_shrinkage_moves_from_the_prior_to_the_data(n: int, expected_minutes: float) -> None:
    pace = learn_pace(PaceInputs(deltas_seconds=(600.0,) * n, configured_minutes=20))
    assert pace is not None
    assert pace.mu.total_seconds() / 60 == pytest.approx(expected_minutes, abs=0.01)
    assert pace.basis == ("learned" if n >= 8 else "configured_duration")


def test_cold_start_range_is_at_least_forty_percent_wide_each_side() -> None:
    pace = learn_pace(PaceInputs(deltas_seconds=(), configured_minutes=10))
    assert pace is not None
    result = estimate_range(
        pace=pace,
        day=_day(last_call=NOW),
        on_site_ahead=10,
        remote_ahead=0,
        p_remote_no_show=0.15,
        ahead_present_target=2,
    )
    cursor = NOW + pace.mu  # the patient in the room just entered
    assert result.state == "cold_start"
    assert result.earliest_at <= cursor + pace.mu * 10 * 0.6
    assert result.latest_at >= cursor + pace.mu * 10 * 1.4 - timedelta(minutes=5)


def test_range_is_skewed_late_rounded_and_recommends_arriving_before_it() -> None:
    deltas = tuple(float(s) for s in range(540, 780, 4))  # 60 samples, ~11 min median
    pace = learn_pace(PaceInputs(deltas_seconds=deltas, configured_minutes=10))
    assert pace is not None and pace.basis == "learned"
    result = estimate_range(
        pace=pace,
        day=_day(),
        on_site_ahead=6,
        remote_ahead=0,
        p_remote_no_show=0.15,
        ahead_present_target=2,
    )
    assert result.state == "known"
    assert result.likely_at - result.earliest_at <= result.latest_at - result.likely_at
    for value in (result.earliest_at, result.latest_at, result.recommended_arrival_at):
        assert value.minute % 5 == 0 and value.second == 0
    assert result.latest_at - result.earliest_at >= timedelta(minutes=20)
    assert NOW - timedelta(minutes=5) <= result.recommended_arrival_at <= result.earliest_at


def test_remote_turns_ahead_count_less_than_people_in_the_room() -> None:
    pace = learn_pace(PaceInputs(deltas_seconds=(600.0,) * 40, configured_minutes=10))
    assert pace is not None
    present = estimate_range(
        pace=pace,
        day=_day(),
        on_site_ahead=10,
        remote_ahead=0,
        p_remote_no_show=0.3,
        ahead_present_target=2,
    )
    remote = estimate_range(
        pace=pace,
        day=_day(),
        on_site_ahead=0,
        remote_ahead=10,
        p_remote_no_show=0.3,
        ahead_present_target=2,
    )
    assert remote.likely_at < present.likely_at
    assert remote_no_show_rate(0, 0) == pytest.approx(0.15)
    assert remote_no_show_rate(20, 20) == pytest.approx((20 + 3) / 40)


def test_before_the_professional_starts_the_range_starts_at_their_usual_start() -> None:
    pace = learn_pace(PaceInputs(deltas_seconds=(600.0,) * 40, configured_minutes=10))
    assert pace is not None
    opening = NOW + timedelta(hours=1)
    result = estimate_range(
        pace=pace,
        day=DayInputs(
            now=NOW,
            opening_today=opening,
            first_call_today=None,
            last_call_today=None,
            usual_lateness=timedelta(minutes=40),
        ),
        on_site_ahead=0,
        remote_ahead=0,
        p_remote_no_show=0.15,
        ahead_present_target=2,
    )
    assert result.state == "doctor_not_started"
    assert result.earliest_at >= opening + timedelta(minutes=40) - pace.sigma - timedelta(minutes=5)
    assert result.recommended_arrival_at >= opening


def test_first_turn_of_a_session_is_never_told_a_time_before_the_session_starts() -> None:
    # Simulated week 2026-11: turn 1 of a session starting at 8:00 was told «entre 7:45 y
    # 8:15» and to be there at 7:45, with the door closed.
    pace = learn_pace(PaceInputs(deltas_seconds=(), configured_minutes=20))
    assert pace is not None
    opening = datetime(2030, 1, 9, 12, 0, tzinfo=UTC)
    result = estimate_range(
        pace=pace,
        day=DayInputs(
            now=opening - timedelta(hours=14),
            opening_today=opening,
            first_call_today=None,
            last_call_today=None,
            usual_lateness=None,
        ),
        on_site_ahead=0,
        remote_ahead=0,
        p_remote_no_show=0.15,
        ahead_present_target=2,
    )
    assert result.earliest_at == opening
    assert result.likely_at == opening
    assert result.recommended_arrival_at == opening
    assert result.latest_at >= opening + timedelta(minutes=20)


def test_a_turn_taken_now_is_never_told_a_time_that_already_passed() -> None:
    # Simulated week 2026-11: a turn taken at 9:07 was told «entre 9:05 y 9:25» and to be
    # there at 9:05 (the clamp to now was rounded down afterwards).
    pace = learn_pace(PaceInputs(deltas_seconds=(), configured_minutes=20))
    assert pace is not None
    now = datetime(2030, 1, 9, 13, 7, tzinfo=UTC)
    for first_call in (None, now - timedelta(minutes=50)):
        result = estimate_range(
            pace=pace,
            day=DayInputs(
                now=now,
                opening_today=now.replace(hour=12, minute=0),
                first_call_today=first_call,
                last_call_today=first_call,
                usual_lateness=None,
            ),
            on_site_ahead=0,
            remote_ahead=0,
            p_remote_no_show=0.15,
            ahead_present_target=2,
        )
        for told in (result.earliest_at, result.likely_at, result.recommended_arrival_at):
            assert told >= now
        assert result.earliest_at == now.replace(minute=10)
        assert result.latest_at - result.earliest_at >= timedelta(minutes=20)


def test_a_later_session_turn_keeps_its_session_start_as_floor_behind_a_long_line() -> None:
    # The whole line's range is the later one (the morning is long), but its early end
    # fell before the afternoon's start: nothing told may be earlier than that start.
    pace = learn_pace(PaceInputs(deltas_seconds=(), configured_minutes=20))
    assert pace is not None
    now = datetime(2030, 1, 9, 12, 0, tzinfo=UTC)
    session_start = now + timedelta(hours=3)
    day_range = estimate_range(
        pace=pace,
        day=DayInputs(
            now=now,
            opening_today=now,
            first_call_today=None,
            last_call_today=None,
            usual_lateness=None,
        ),
        on_site_ahead=9,
        remote_ahead=0,
        p_remote_no_show=0.15,
        ahead_present_target=2,
    )
    assert day_range.earliest_at < session_start < day_range.likely_at  # the scenario holds
    floored = later_session_floor(
        day_range,
        pace=pace,
        now=now,
        session_start=session_start,
        on_site_ahead=0,
        remote_ahead=0,
        p_remote_no_show=0.15,
        ahead_present_target=2,
    )
    assert floored.earliest_at == session_start
    assert floored.recommended_arrival_at == session_start
    assert floored.likely_at == day_range.likely_at
    assert floored.latest_at == day_range.latest_at


def _simulated_coverage(seed: int) -> float:
    """One day with 30 present patients; every waiting patient is told a range after
    each call. Coverage = share of (estimate, actual call) pairs inside the range."""

    rng = random.Random(seed)

    def duration() -> float:  # lognormal, median 12 min, right tail
        return math.exp(rng.gauss(math.log(720.0), 0.45))

    history = tuple(min(max(duration(), 60.0), 10_800.0) for _ in range(200))
    pace = learn_pace(PaceInputs(deltas_seconds=history, configured_minutes=12))
    assert pace is not None and pace.basis == "learned"
    start = NOW
    calls = [start]
    for _ in range(29):
        calls.append(calls[-1] + timedelta(seconds=duration()))
    inside = total = 0
    for called_index in range(len(calls)):
        now = calls[called_index] + timedelta(seconds=30)
        day = DayInputs(
            now=now,
            opening_today=start,
            first_call_today=start,
            last_call_today=calls[called_index],
            usual_lateness=None,
        )
        for patient in range(called_index + 1, len(calls)):
            ahead = patient - called_index - 1
            result = estimate_range(
                pace=pace,
                day=day,
                on_site_ahead=ahead,
                remote_ahead=0,
                p_remote_no_show=0.15,
                ahead_present_target=2,
            )
            total += 1
            inside += result.earliest_at <= calls[patient] <= result.latest_at
    return inside / total


def test_seeded_simulated_days_keep_at_least_80_percent_of_calls_inside_the_range() -> None:
    # One day's calls are strongly correlated (a slow morning shifts every estimate), so
    # the goal is measured like the product measures it: over many days (here 40
    # seeded days of 30 patients each), as the coverage tracking does over 2 weeks.
    coverages = [_simulated_coverage(seed) for seed in range(40)]
    assert sum(coverages) / len(coverages) >= 0.80


def test_low_measured_coverage_widens_the_range_and_good_coverage_does_not() -> None:
    from request_engine.modules.queue.domain.turn_estimate import widen_for_coverage

    pace = learn_pace(PaceInputs(deltas_seconds=(600.0,) * 40, configured_minutes=10))
    assert pace is not None
    assert widen_for_coverage(pace, measured=50, coverage=0.9) == pace
    assert widen_for_coverage(pace, measured=10, coverage=0.2) == pace  # too few calls
    wider = widen_for_coverage(pace, measured=50, coverage=0.5)
    assert wider.sigma == pace.sigma * (0.85 / 0.5)
    assert widen_for_coverage(pace, measured=50, coverage=0.1).sigma == pace.sigma * 2
