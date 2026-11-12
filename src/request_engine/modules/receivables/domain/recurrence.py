"""Recurring charge plans: the RRULE subset and its occurrence dates (N6, pure).

Design: ``request-engine-app/docs/planes/notificaciones-genericas.md`` §2.3 (a business's
own recurring plan — subscriptions, memberships, school fees — generates one receivable
per period, each with its reminder ladder).

Accepted subset (RFC 5545 syntax, ``;``-separated, case-insensitive keys):

* ``FREQ=WEEKLY|MONTHLY|YEARLY`` (required);
* ``INTERVAL=n`` (1-52, default 1);
* ``BYDAY=MO,TU,…`` (WEEKLY only; default the start date's weekday);
* ``BYMONTHDAY=d`` (MONTHLY / YEARLY, 1-31; default the start date's day). A day past the
  end of a month falls on that month's LAST day (31 → 30 Apr, 28/29 Feb): a monthly fee
  is never skipped;
* at most one of ``COUNT=n`` (1-500) or ``UNTIL=YYYYMMDD`` (inclusive); neither = open.

YEARLY repeats the start date's month. Occurrences never precede ``start_date``. Indices
are 0-based and stable: the i-th occurrence of a plan is always the same date, so
generation is idempotent by (plan, date).
"""

from __future__ import annotations

import calendar
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Final

from request_engine.modules.receivables.domain.reminders import ReceivableValueInvalid

_FREQS: Final = ("WEEKLY", "MONTHLY", "YEARLY")
_DAYS: Final = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
MAX_COUNT = 500
MAX_INTERVAL = 52
MAX_RULE_LENGTH = 200


class RecurrenceInvalid(ReceivableValueInvalid):
    """The rule is outside the accepted RRULE subset."""


@dataclass(frozen=True, slots=True)
class Recurrence:
    freq: str
    interval: int
    by_day: tuple[int, ...]  # weekday numbers (0 = Monday), WEEKLY only
    by_month_day: int | None
    count: int | None
    until: date | None

    def canonical(self) -> str:
        parts = [f"FREQ={self.freq}"]
        if self.interval != 1:
            parts.append(f"INTERVAL={self.interval}")
        if self.by_day:
            parts.append("BYDAY=" + ",".join(_DAYS[day] for day in self.by_day))
        if self.by_month_day is not None:
            parts.append(f"BYMONTHDAY={self.by_month_day}")
        if self.count is not None:
            parts.append(f"COUNT={self.count}")
        if self.until is not None:
            parts.append(f"UNTIL={self.until.strftime('%Y%m%d')}")
        return ";".join(parts)


def parse_recurrence(rule: str) -> Recurrence:
    if not rule or len(rule) > MAX_RULE_LENGTH:
        raise RecurrenceInvalid("rrule must be 1-200 characters")
    fields: dict[str, str] = {}
    for part in rule.strip().removeprefix("RRULE:").split(";"):
        if not part:
            continue
        key, separator, value = part.partition("=")
        key = key.strip().upper()
        if not separator or not value.strip() or key in fields:
            raise RecurrenceInvalid(f"malformed rrule part: {part!r}")
        fields[key] = value.strip().upper()
    unknown = set(fields) - {"FREQ", "INTERVAL", "BYDAY", "BYMONTHDAY", "COUNT", "UNTIL"}
    if unknown:
        raise RecurrenceInvalid(f"unsupported rrule part: {sorted(unknown)[0]}")
    freq = fields.get("FREQ")
    if freq not in _FREQS:
        raise RecurrenceInvalid("FREQ must be WEEKLY, MONTHLY or YEARLY")
    interval = _bounded(fields.get("INTERVAL", "1"), 1, MAX_INTERVAL, "INTERVAL")
    by_day: tuple[int, ...] = ()
    if "BYDAY" in fields:
        if freq != "WEEKLY":
            raise RecurrenceInvalid("BYDAY is accepted only with FREQ=WEEKLY")
        names = fields["BYDAY"].split(",")
        if any(name not in _DAYS for name in names) or len(set(names)) != len(names):
            raise RecurrenceInvalid("BYDAY lists distinct days MO..SU")
        by_day = tuple(sorted(_DAYS.index(name) for name in names))
    by_month_day: int | None = None
    if "BYMONTHDAY" in fields:
        if freq == "WEEKLY":
            raise RecurrenceInvalid("BYMONTHDAY is accepted only with MONTHLY or YEARLY")
        by_month_day = _bounded(fields["BYMONTHDAY"], 1, 31, "BYMONTHDAY")
    if "COUNT" in fields and "UNTIL" in fields:
        raise RecurrenceInvalid("use COUNT or UNTIL, not both")
    count = _bounded(fields["COUNT"], 1, MAX_COUNT, "COUNT") if "COUNT" in fields else None
    until: date | None = None
    if "UNTIL" in fields:
        raw = fields["UNTIL"][:8]
        try:
            until = date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
        except ValueError as exc:
            raise RecurrenceInvalid("UNTIL must be YYYYMMDD") from exc
    return Recurrence(freq, interval, by_day, by_month_day, count, until)


def _bounded(raw: str, low: int, high: int, name: str) -> int:
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise RecurrenceInvalid(f"{name} must be an integer {low}-{high}")
    return int(raw)


def occurrences(rule: Recurrence, start: date) -> Iterator[tuple[int, date]]:
    """(index, date) in order from ``start`` (inclusive), honoring COUNT / UNTIL."""

    for index, day in enumerate(_candidates(rule, start)):
        if rule.count is not None and index >= rule.count:
            return
        if rule.until is not None and day > rule.until:
            return
        yield index, day


def occurrences_between(
    rule: Recurrence, start: date, *, first: date, last: date
) -> list[tuple[int, date]]:
    """The occurrences whose date is within ``[first, last]``."""

    result: list[tuple[int, date]] = []
    for index, day in occurrences(rule, start):
        if day > last:
            break
        if day >= first:
            result.append((index, day))
    return result


def _candidates(rule: Recurrence, start: date) -> Iterator[date]:
    if rule.freq == "WEEKLY":
        days = rule.by_day or (start.weekday(),)
        week = start - timedelta(days=start.weekday())
        while True:
            for weekday in days:
                day = week + timedelta(days=weekday)
                if day >= start:
                    yield day
            week += timedelta(weeks=rule.interval)
    month_day = rule.by_month_day or start.day
    step = rule.interval if rule.freq == "MONTHLY" else 12 * rule.interval
    year, month = start.year, start.month
    while True:
        last_day = calendar.monthrange(year, month)[1]
        day = date(year, month, min(month_day, last_day))
        if day >= start:
            yield day
        month += step
        year += (month - 1) // 12
        month = (month - 1) % 12 + 1
        if year > 9998:
            return
