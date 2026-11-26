"""Estimator v2: an honest range for «when will they call me» (design ``fila`` §3.3).

Pure arithmetic, no model. The observation is the interval between two consecutive
calls of the same queue and day («cada cuánto pasa uno»), counted only when the later
patient was already in the room at the earlier call (the professional did not wait
idle) and the earlier patient was not a no-show; intervals under 60 s or over 90 min are
discarded by the source. It includes changeover, paperwork and short pauses, which is
what the waiting room experiences.

* Pace: ``mu = (n * center + N0 * prior) / (n + N0)`` (center = mean clipped at
  Q3 + 3*IQR) with ``N0 = 8`` and ``prior = configured service duration * 1.15``.
  With ``n < N0`` the basis is ``configured_duration`` and the range widens to ±40 %.
  Without a configured duration the prior is ``GENERAL_AVERAGE_MINUTES`` (basis
  ``general_average``, same ±40 %) until the queue has 8 calls of its own (2026-11-17).
* Spread: ``sigma`` = max(IQR / 1.35, clipped deviation), shrunk the same way towards
  ``0.4 * mu``.
* Effective people ahead: ``k = on_site + remote * (1 - p_remote_no_show)``.
* Start: the professional's first call today; before it, today's opening plus their
  usual lateness on this weekday (median of first call - opening), never before now.
* ``likely = cursor + k*mu``; ``earliest = likely - 1.28*sigma*sqrt(k+1)``;
  ``latest = likely + 1.645*sigma*sqrt(k+1)`` (skewed late: long waits are the costly
  misses). Rounded to 5 minutes; at least 20 minutes wide. No time told is before now
  (rounded up to the next 5 minutes) and, while the professional has not called anyone,
  none is before the start of the day or session (2026-11-25: a range said «7:45» for an
  8:00 start and «9:05» at 9:07).
* Recommended arrival: when about ``approaching_ahead_present`` people remain ahead,
  minus 10 minutes, never before opening nor before now.
"""

import math
import statistics
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta

PRIOR_WEIGHT = 8
# Normal quantiles 10 % / 95 %: an 85 % nominal range. The design's 1.0/1.28 is only 74 %
# nominal and reached 72 % in the seeded simulation, below the 80 % goal.
Z_EARLY = 1.28
Z_LATE = 1.645
PRIOR_FACTOR = 1.15
COLD_WIDEN = 0.40
MIN_WIDTH = timedelta(minutes=20)
ARRIVAL_MARGIN = timedelta(minutes=10)
# Minutes between two calls (visit plus changeover) of a general medical consultation by
# arrival order, used only while a queue has neither a configured duration nor 8 calls of its
# own; widened ±40 % like any cold start. To be replaced by the platform's own median once
# enough queues have history.
GENERAL_AVERAGE_MINUTES = 15.0
REMOTE_NO_SHOW_PRIOR = 0.15
REMOTE_NO_SHOW_PRIOR_WEIGHT = 20


@dataclass(frozen=True, slots=True)
class PaceInputs:
    deltas_seconds: tuple[float, ...]
    configured_minutes: float | None


@dataclass(frozen=True, slots=True)
class Pace:
    mu: timedelta
    sigma: timedelta
    sample_count: int
    basis: str  # learned | configured_duration (widened ±40 %)


@dataclass(frozen=True, slots=True)
class DayInputs:
    now: datetime
    opening_today: datetime | None
    first_call_today: datetime | None
    last_call_today: datetime | None
    usual_lateness: timedelta | None


@dataclass(frozen=True, slots=True)
class Range:
    state: str
    earliest_at: datetime
    likely_at: datetime
    latest_at: datetime
    recommended_arrival_at: datetime


def learn_pace(inputs: PaceInputs) -> Pace | None:
    samples = sorted(inputs.deltas_seconds)
    n = len(samples)
    prior = inputs.configured_minutes * 60 * PRIOR_FACTOR if inputs.configured_minutes else None
    cold_basis = "configured_duration"
    if prior is None and n < PRIOR_WEIGHT:
        # Nothing configured and too few calls (a new queue: by arrival order the owner is
        # never asked how long a visit lasts). Owner decision 2026-11-17: a wide range from a
        # general average, blended with this queue's own calls from the first one on, instead
        # of only «N ahead» until 8 calls. The remote patient is also told «le escribo cuando
        # falten 2», which is what makes them come on time.
        prior = GENERAL_AVERAGE_MINUTES * 60
        cold_basis = "general_average"
    center, spread = _robust_center_and_spread(samples)
    if prior is None:
        mu = center
        sigma = spread if n >= 4 else 0.4 * center
    else:
        mu = (n * center + PRIOR_WEIGHT * prior) / (n + PRIOR_WEIGHT)
        observed_sigma = spread if n >= 4 else 0.0
        sigma = (n * observed_sigma + PRIOR_WEIGHT * 0.4 * mu) / (n + PRIOR_WEIGHT)
    basis = "learned" if n >= PRIOR_WEIGHT else cold_basis
    return Pace(
        mu=timedelta(seconds=mu),
        sigma=timedelta(seconds=max(sigma, 0.15 * mu)),
        sample_count=n,
        basis=basis,
    )


def _robust_center_and_spread(samples: list[float]) -> tuple[float, float]:
    """Winsorized mean and the larger of IQR/1.35 and the winsorized deviation.

    A wait is a *sum* of durations, so its center is the mean, not the median: with the
    right-skewed durations of a consultation the median under-estimates every sum (the
    first seeded simulation proved it: 54 % coverage). Values beyond the upper Tukey
    fence (Q3 + 3*IQR) are clipped to it, so one forgotten «llamar» (a 3-hour gap) does
    not drag the pace, while the ordinary right tail still counts.
    """

    n = len(samples)
    if n == 0:
        return 0.0, 0.0
    if n < 4:
        return statistics.median(samples), 0.0
    q1, _, q3 = statistics.quantiles(samples, n=4, method="inclusive")
    fence = q3 + 3 * (q3 - q1)
    clipped = [min(value, fence) for value in samples]
    return statistics.fmean(clipped), max((q3 - q1) / 1.35, statistics.pstdev(clipped))


COVERAGE_FLOOR = 0.70
COVERAGE_TARGET = 0.85
COVERAGE_MIN_CALLS = 20


def widen_for_coverage(pace: Pace, *, measured: int, coverage: float | None) -> Pace:
    """Self-calibration: when fewer than 70 % of a queue's recent calls fell inside the
    range told (at least 20 calls), widen sigma by target/observed (at most twice)."""

    if coverage is None or measured < COVERAGE_MIN_CALLS or coverage >= COVERAGE_FLOOR:
        return pace
    factor = min(2.0, COVERAGE_TARGET / max(coverage, 0.05))
    return replace(pace, sigma=pace.sigma * factor)


def remote_no_show_rate(no_shows: int, remote_closed: int) -> float:
    return (no_shows + REMOTE_NO_SHOW_PRIOR * REMOTE_NO_SHOW_PRIOR_WEIGHT) / (
        remote_closed + REMOTE_NO_SHOW_PRIOR_WEIGHT
    )


def _round_down(value: datetime) -> datetime:
    minute = value.minute - value.minute % 5
    return value.replace(minute=minute, second=0, microsecond=0)


def _round_up(value: datetime) -> datetime:
    floor = _round_down(value)
    return floor if floor == value else floor + timedelta(minutes=5)


def estimate_range(
    *,
    pace: Pace,
    day: DayInputs,
    on_site_ahead: int,
    remote_ahead: int,
    p_remote_no_show: float,
    ahead_present_target: int,
) -> Range:
    k = on_site_ahead + remote_ahead * (1.0 - p_remote_no_show)
    if day.first_call_today is None:
        planned = day.opening_today
        if planned is not None and day.usual_lateness is not None:
            planned = planned + day.usual_lateness
        cursor = max(day.now, planned) if planned is not None else day.now
        state = "doctor_not_started"
    else:
        in_course = day.now - (day.last_call_today or day.now)
        cursor = day.now + max(pace.mu - in_course, timedelta(0))
        state = "known" if pace.basis == "learned" else "cold_start"
    # +1: the visit in course is uncertain too.
    spread = pace.sigma * math.sqrt(k + 1.0)
    likely = cursor + pace.mu * k
    earliest = likely - spread * Z_EARLY
    latest = likely + spread * Z_LATE
    if pace.basis != "learned":
        earliest = min(earliest, cursor + pace.mu * k * (1 - COLD_WIDEN))
        latest = max(latest, cursor + pace.mu * k * (1 + COLD_WIDEN))
    # Nobody is told a time that already passed, nor one before the day (or the session)
    # starts while the professional has not called anyone. The floors are rounded up: a
    # range rounded down after the clamp said «9:05» at 9:07 and «7:45» for an 8:00 start.
    not_before = _round_up(day.now)
    if day.first_call_today is None and day.opening_today is not None:
        not_before = max(not_before, _round_up(day.opening_today))
    earliest, latest = max(_round_down(earliest), not_before), _round_up(latest)
    if latest - earliest < MIN_WIDTH:
        latest = earliest + MIN_WIDTH
    likely_rounded = min(max(_round_down(likely), earliest), latest)
    k_target = max(k - ahead_present_target, 0.0)
    target = cursor + pace.mu * k_target - pace.sigma * math.sqrt(max(k_target, 1.0))
    arrival_floor = _round_up(day.now)
    if day.opening_today is not None:
        arrival_floor = max(arrival_floor, _round_up(day.opening_today))
    recommended = max(_round_down(target - ARRIVAL_MARGIN), arrival_floor)
    return Range(
        state=state,
        earliest_at=earliest,
        likely_at=likely_rounded,
        latest_at=latest,
        # ``earliest`` already respects now and the start, so the minimum never goes back.
        recommended_arrival_at=min(recommended, earliest),
    )


def later_session_floor(
    day_range: Range,
    *,
    pace: Pace,
    now: datetime,
    session_start: datetime,
    on_site_ahead: int,
    remote_ahead: int,
    p_remote_no_show: float,
    ahead_present_target: int,
) -> Range:
    """A turn of a later session (ADR 0030: «la tarde») is never told a time before its
    session starts, and the people of its own session ahead go after that start: the
    range is the later of the whole line's range (the morning ahead included, «conforme se
    mueva la fila») and the one counted from the session's start with only the session's
    own turns ahead. The doctor's state («already calling») stays the whole line's."""

    from_session = estimate_range(
        pace=pace,
        day=DayInputs(
            now=now,
            opening_today=session_start,
            first_call_today=None,
            last_call_today=None,
            usual_lateness=None,
        ),
        on_site_ahead=on_site_ahead,
        remote_ahead=remote_ahead,
        p_remote_no_show=p_remote_no_show,
        ahead_present_target=ahead_present_target,
    )
    if from_session.likely_at > day_range.likely_at:
        return replace(from_session, state=day_range.state)
    start = _round_up(session_start)
    if day_range.earliest_at >= start:
        return day_range
    # The whole line's range is the later one, but its early end still fell before the
    # session's start: the session's own start is the floor of everything told.
    latest = max(day_range.latest_at, start + MIN_WIDTH)
    return replace(
        day_range,
        earliest_at=start,
        likely_at=min(max(day_range.likely_at, start), latest),
        latest_at=latest,
        recommended_arrival_at=start,
    )


def usual_start_label(opening: time | None, lateness: timedelta | None) -> str | None:
    if opening is None or lateness is None:
        return None
    start = datetime.combine(datetime(2000, 1, 3).date(), opening) + lateness
    return start.strftime("%H:%M")
