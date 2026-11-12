"""The recurring-plan RRULE subset (N6, pure).

Protected contract: only FREQ=WEEKLY|MONTHLY|YEARLY with INTERVAL, BYDAY (weekly),
BYMONTHDAY (monthly/yearly), COUNT or UNTIL is accepted; occurrence dates are stable by
index (generation idempotency); a month without the day bills on its last day; COUNT and
UNTIL bound the plan.

Plausible defects: a 31st-of-month plan skipping February (a missed monthly fee); COUNT
off by one; UNTIL exclusive; BYDAY ignored; an unsupported part silently accepted (a
DAILY plan billing every day); the same period getting two dates.
"""

from datetime import date

import pytest

from request_engine.modules.receivables.domain.recurrence import (
    RecurrenceInvalid,
    occurrences,
    occurrences_between,
    parse_recurrence,
)

pytestmark = [pytest.mark.unit, pytest.mark.contract]


def _dates(rule: str, start: date, n: int) -> list[date]:
    found: list[date] = []
    for _, day in occurrences(parse_recurrence(rule), start):
        found.append(day)
        if len(found) == n:
            break
    return found


def test_monthly_on_the_31st_bills_the_last_day_of_short_months() -> None:
    assert _dates("FREQ=MONTHLY;BYMONTHDAY=31", date(2027, 1, 15), 4) == [
        date(2027, 1, 31),
        date(2027, 2, 28),
        date(2027, 3, 31),
        date(2027, 4, 30),
    ]


def test_monthly_defaults_to_the_start_day_and_interval_skips_months() -> None:
    assert _dates("FREQ=MONTHLY;INTERVAL=2", date(2027, 1, 5), 3) == [
        date(2027, 1, 5),
        date(2027, 3, 5),
        date(2027, 5, 5),
    ]


def test_weekly_byday_lists_each_day_in_order_from_the_start() -> None:
    # 2027-01-06 is a Wednesday: Monday of that week is before the start.
    assert _dates("FREQ=WEEKLY;BYDAY=MO,WE,FR", date(2027, 1, 6), 4) == [
        date(2027, 1, 6),
        date(2027, 1, 8),
        date(2027, 1, 11),
        date(2027, 1, 13),
    ]
    assert _dates("FREQ=WEEKLY;INTERVAL=2", date(2027, 1, 6), 2) == [
        date(2027, 1, 6),
        date(2027, 1, 20),
    ]


def test_yearly_keeps_the_start_month_and_clamps_february_29() -> None:
    assert _dates("FREQ=YEARLY", date(2028, 2, 29), 2) == [date(2028, 2, 29), date(2029, 2, 28)]


def test_count_and_until_bound_the_plan_inclusively() -> None:
    assert len(list(occurrences(parse_recurrence("FREQ=MONTHLY;COUNT=3"), date(2027, 1, 5)))) == 3
    until = list(occurrences(parse_recurrence("FREQ=MONTHLY;UNTIL=20270305"), date(2027, 1, 5)))
    assert [day for _, day in until] == [date(2027, 1, 5), date(2027, 2, 5), date(2027, 3, 5)]


def test_indices_are_stable_whatever_window_is_asked() -> None:
    rule = parse_recurrence("FREQ=MONTHLY;BYMONTHDAY=10")
    start = date(2027, 1, 1)
    window = occurrences_between(rule, start, first=date(2027, 3, 1), last=date(2027, 4, 30))
    assert window == [(2, date(2027, 3, 10)), (3, date(2027, 4, 10))]
    assert parse_recurrence(" freq=monthly;bymonthday=10 ").canonical() == (
        "FREQ=MONTHLY;BYMONTHDAY=10"
    )


@pytest.mark.parametrize(
    "rule",
    [
        "FREQ=DAILY",
        "FREQ=MONTHLY;BYDAY=MO",
        "FREQ=WEEKLY;BYMONTHDAY=3",
        "FREQ=MONTHLY;COUNT=2;UNTIL=20270101",
        "FREQ=MONTHLY;COUNT=0",
        "FREQ=MONTHLY;INTERVAL=0",
        "FREQ=MONTHLY;BYMONTHDAY=32",
        "FREQ=MONTHLY;BYSETPOS=1",
        "FREQ=MONTHLY;UNTIL=2027-01-01",
        "FREQ=WEEKLY;BYDAY=MO,MO",
        "",
    ],
)
def test_rules_outside_the_subset_are_refused(rule: str) -> None:
    with pytest.raises(RecurrenceInvalid):
        parse_recurrence(rule)
