"""Receivable values, the per-business reminder policy and the notice plan (pure).

Design: `request-engine-app/docs/planes/agente-de-equipo-y-cobros.md` §5 (owner,
2026-11-12). The engine owns what a patient owes and when to remind; Channels writes
the text. Nothing here talks to a database or a clock.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

EXTERNAL_REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,127}$")
CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")
MAX_AMOUNT = Decimal("9999999999.99")
MAX_CONCEPT = 140
MAX_URL = 2048
_DOMAIN_PATTERN = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
# Business default when neither the policy nor the organization names a timezone
# (the product serves Dominican practices first).
DEFAULT_TIMEZONE = "America/Santo_Domingo"


class ReceivableStatus(StrEnum):
    PENDING = "pending"
    PAID = "paid"
    CANCELLED = "cancelled"


class PaymentNoticePurpose(StrEnum):
    DUE_SOON = "payment_due_soon"
    DUE_TODAY = "payment_due_today"
    OVERDUE = "payment_overdue"


class Resolution(StrEnum):
    PARTY_ID = "party_id"
    CEDULA = "cedula"
    PHONE = "phone"
    EMAIL = "email"
    UNRESOLVED = "unresolved"


class ReceivableValueInvalid(ValueError):
    """A receivable field is outside its closed shape."""


class PaymentUrlNotAllowed(ValueError):
    """The payment link is not https or its host is not an authorized domain."""


def validate_external_ref(value: str) -> str:
    if EXTERNAL_REF_PATTERN.fullmatch(value) is None:
        raise ReceivableValueInvalid(
            "external_ref must be 1-128 characters: letters, digits, '.', '_', ':' or '-'"
        )
    return value


def validate_amount(value: Decimal) -> Decimal:
    try:
        quantized = value.quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise ReceivableValueInvalid("amount must be a decimal with at most 2 places") from exc
    if quantized != value or not (Decimal("0") < value <= MAX_AMOUNT):
        raise ReceivableValueInvalid("amount must be positive with at most 2 decimal places")
    return quantized


def validate_currency(value: str) -> str:
    if CURRENCY_PATTERN.fullmatch(value) is None:
        raise ReceivableValueInvalid("currency must be an ISO 4217 code such as DOP or USD")
    return value


def validate_concept(value: str) -> str:
    concept = " ".join(value.split())
    if not 1 <= len(concept) <= MAX_CONCEPT:
        raise ReceivableValueInvalid(f"concept must contain 1-{MAX_CONCEPT} characters")
    return concept


def normalize_domains(domains: tuple[str, ...]) -> tuple[str, ...]:
    normalized: list[str] = []
    for raw in domains:
        domain = raw.strip().lower().rstrip(".")
        if _DOMAIN_PATTERN.fullmatch(domain) is None:
            raise ReceivableValueInvalid(f"invalid payment domain: {raw!r}")
        normalized.append(domain)
    if len(set(normalized)) != len(normalized):
        raise ReceivableValueInvalid("allowed_payment_domains must not contain duplicates")
    if len(normalized) > 20:
        raise ReceivableValueInvalid("at most 20 payment domains")
    return tuple(sorted(normalized))


def validate_payment_url(url: str | None, allowed_domains: tuple[str, ...]) -> str | None:
    """Accept only an https link whose host is an authorized domain or a subdomain of it."""

    if url is None:
        return None
    if len(url) > MAX_URL or any(ch.isspace() for ch in url):
        raise PaymentUrlNotAllowed("payment_url is not a valid link")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https" or not host or parts.username or parts.password:
        raise PaymentUrlNotAllowed("payment_url must be an https link without credentials")
    if parts.port not in (None, 443):
        raise PaymentUrlNotAllowed("payment_url must use the default https port")
    if not any(host == domain or host.endswith(f".{domain}") for domain in allowed_domains):
        raise PaymentUrlNotAllowed("payment_url host is not an authorized payment domain")
    return url


@dataclass(frozen=True, slots=True)
class ReminderPolicy:
    """When to remind, per business. Defaults: 3 days before, on the day, once 3 days late."""

    enabled: bool = True
    days_before: int = 3
    on_due_date: bool = True
    overdue_every_days: int = 3
    overdue_max: int = 1
    send_local_time: time = time(9, 0)
    timezone: str | None = None
    allowed_payment_domains: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not 0 <= self.days_before <= 30:
            raise ReceivableValueInvalid("days_before must be between 0 and 30 (0 = none)")
        if not 1 <= self.overdue_every_days <= 30:
            raise ReceivableValueInvalid("overdue_every_days must be between 1 and 30")
        if not 0 <= self.overdue_max <= 10:
            raise ReceivableValueInvalid("overdue_max must be between 0 and 10 (0 = none)")
        if self.send_local_time.tzinfo is not None:
            raise ReceivableValueInvalid("send_local_time is a local wall-clock time")
        if self.timezone is not None:
            resolve_zone(self.timezone)


def resolve_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ReceivableValueInvalid(f"unknown timezone: {name}") from exc


@dataclass(frozen=True, slots=True)
class PlannedNotice:
    purpose: PaymentNoticePurpose
    ordinal: int
    due_at: datetime


def plan_notices(
    *, due_date: date, policy: ReminderPolicy, timezone: str, now: datetime
) -> tuple[PlannedNotice, ...]:
    """The reminders still ahead for one pending receivable, earliest first.

    ``days_before`` days before, on the due date, then every ``overdue_every_days``
    up to ``overdue_max`` times, each at ``send_local_time`` in ``timezone``. Moments
    already past are not planned (a late import does not burst old reminders).
    """

    if not policy.enabled:
        return ()
    zone = resolve_zone(timezone)

    def at(day: date) -> datetime:
        return datetime.combine(day, policy.send_local_time, tzinfo=zone).astimezone(UTC)

    plan: list[PlannedNotice] = []
    if policy.days_before > 0:
        plan.append(
            PlannedNotice(
                PaymentNoticePurpose.DUE_SOON, 1, at(due_date - timedelta(days=policy.days_before))
            )
        )
    if policy.on_due_date:
        plan.append(PlannedNotice(PaymentNoticePurpose.DUE_TODAY, 1, at(due_date)))
    for ordinal in range(1, policy.overdue_max + 1):
        day = due_date + timedelta(days=policy.overdue_every_days * ordinal)
        plan.append(PlannedNotice(PaymentNoticePurpose.OVERDUE, ordinal, at(day)))
    return tuple(item for item in plan if item.due_at > now)
