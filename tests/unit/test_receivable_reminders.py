"""Receivable value rules and the reminder plan (INV-RECEIVABLE-001, pure domain).

Catches: a plan in UTC instead of the business's local 09:00, past moments planned (a
late import bursting old reminders), a disabled policy still planning, subdomain look-
alikes (``pagos-rd.example.evil``) or http links accepted, and amounts with 3 decimals.
"""

from datetime import UTC, date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from request_engine.modules.communications.domain.notification_program import expand_program
from request_engine.modules.receivables.adapters.db.receivable_state import program_steps
from request_engine.modules.receivables.application.commands import ReminderPolicyState
from request_engine.modules.receivables.domain.reminders import (
    PaymentNoticePurpose,
    PaymentUrlNotAllowed,
    ReceivableValueInvalid,
    ReminderPolicy,
    validate_amount,
    validate_payment_url,
)

_DUE = date(2030, 1, 10)
_EARLY = datetime(2029, 12, 1, tzinfo=UTC)


def _plan(policy: ReminderPolicy, zone: str, now: datetime) -> list[tuple[str, datetime]]:
    """The policy through the real path: receivables ladder -> Communications program
    steps -> expansion against the due date's local midnight."""

    state = ReminderPolicyState(policy=policy, effective_timezone=zone, revision=1)
    anchor = datetime.combine(_DUE, time(0, 0), tzinfo=ZoneInfo(zone))
    planned = expand_program(program_steps(state), anchor_at=anchor, timezone=zone, now=now)
    return [(item.step.purpose, item.due_at) for item in planned]


def test_default_plan_is_three_days_before_on_the_day_and_once_three_days_late() -> None:
    plan = _plan(ReminderPolicy(), "America/Santo_Domingo", _EARLY)
    # Santo Domingo is UTC-4 all year: 09:00 local = 13:00 UTC.
    assert plan == [
        (PaymentNoticePurpose.DUE_SOON.value, datetime(2030, 1, 7, 13, tzinfo=UTC)),
        (PaymentNoticePurpose.DUE_TODAY.value, datetime(2030, 1, 10, 13, tzinfo=UTC)),
        (PaymentNoticePurpose.OVERDUE.value, datetime(2030, 1, 13, 13, tzinfo=UTC)),
    ]


def test_only_moments_still_ahead_are_planned_and_a_disabled_policy_plans_nothing() -> None:
    late = datetime(2030, 1, 9, tzinfo=UTC)
    policy = ReminderPolicy(overdue_every_days=2, overdue_max=2, send_local_time=time(8, 30))
    plan = _plan(policy, "America/Santo_Domingo", late)
    assert [purpose for purpose, _ in plan] == [
        PaymentNoticePurpose.DUE_TODAY.value,
        PaymentNoticePurpose.OVERDUE.value,
        PaymentNoticePurpose.OVERDUE.value,
    ]
    assert plan[-1][1] == datetime(2030, 1, 14, 12, 30, tzinfo=UTC)
    assert _plan(ReminderPolicy(enabled=False), "UTC", _EARLY) == []


def test_the_widest_policy_still_fits_one_program() -> None:
    widest = ReminderPolicy(days_before=30, overdue_every_days=30, overdue_max=10)
    assert len(_plan(widest, "UTC", _EARLY)) == 12


def test_payment_links_only_on_authorized_https_domains() -> None:
    domains = ("pagos-rd.example",)
    ok = "https://cobros.pagos-rd.example/r/1"
    assert validate_payment_url(ok, domains) == ok
    assert validate_payment_url(None, ()) is None
    for bad in (
        "http://cobros.pagos-rd.example/r/1",
        "https://pagos-rd.example.evil/r/1",
        "https://evilpagos-rd.example/r/1",
        "https://user:pw@pagos-rd.example/r/1",
        "https://pagos-rd.example:8443/r/1",
    ):
        with pytest.raises(PaymentUrlNotAllowed):
            validate_payment_url(bad, domains)
    with pytest.raises(PaymentUrlNotAllowed):
        validate_payment_url(ok, ())


def test_amount_is_positive_with_two_decimals() -> None:
    assert validate_amount(Decimal("1500.5")) == Decimal("1500.50")
    for bad in (Decimal("0"), Decimal("-1"), Decimal("1.005")):
        with pytest.raises(ReceivableValueInvalid):
            validate_amount(bad)
