"""Receivable value rules and the reminder plan (INV-RECEIVABLE-001, pure domain).

Catches: a plan in UTC instead of the business's local 09:00, past moments planned (a
late import bursting old reminders), a disabled policy still planning, subdomain look-
alikes (``pagos-rd.example.evil``) or http links accepted, and amounts with 3 decimals.
"""

from datetime import UTC, date, datetime, time
from decimal import Decimal

import pytest

from request_engine.modules.receivables.domain.reminders import (
    PaymentNoticePurpose,
    PaymentUrlNotAllowed,
    ReceivableValueInvalid,
    ReminderPolicy,
    plan_notices,
    validate_amount,
    validate_payment_url,
)

_DUE = date(2030, 1, 10)
_EARLY = datetime(2029, 12, 1, tzinfo=UTC)


def test_default_plan_is_three_days_before_on_the_day_and_once_three_days_late() -> None:
    plan = plan_notices(
        due_date=_DUE, policy=ReminderPolicy(), timezone="America/Santo_Domingo", now=_EARLY
    )
    # Santo Domingo is UTC-4 all year: 09:00 local = 13:00 UTC.
    assert [(item.purpose, item.ordinal, item.due_at) for item in plan] == [
        (PaymentNoticePurpose.DUE_SOON, 1, datetime(2030, 1, 7, 13, tzinfo=UTC)),
        (PaymentNoticePurpose.DUE_TODAY, 1, datetime(2030, 1, 10, 13, tzinfo=UTC)),
        (PaymentNoticePurpose.OVERDUE, 1, datetime(2030, 1, 13, 13, tzinfo=UTC)),
    ]


def test_only_moments_still_ahead_are_planned_and_a_disabled_policy_plans_nothing() -> None:
    late = datetime(2030, 1, 9, tzinfo=UTC)
    policy = ReminderPolicy(overdue_every_days=2, overdue_max=2, send_local_time=time(8, 30))
    plan = plan_notices(due_date=_DUE, policy=policy, timezone="America/Santo_Domingo", now=late)
    assert [(item.purpose, item.ordinal) for item in plan] == [
        (PaymentNoticePurpose.DUE_TODAY, 1),
        (PaymentNoticePurpose.OVERDUE, 1),
        (PaymentNoticePurpose.OVERDUE, 2),
    ]
    assert plan[-1].due_at == datetime(2030, 1, 14, 12, 30, tzinfo=UTC)
    disabled = ReminderPolicy(enabled=False)
    assert plan_notices(due_date=_DUE, policy=disabled, timezone="UTC", now=_EARLY) == ()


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
