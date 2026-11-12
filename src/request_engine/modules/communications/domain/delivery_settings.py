"""A business's delivery settings: which channels it uses and how (N1, N2, N3).

One revisioned document per organization (``organization_delivery_settings``), absent =
the defaults below:

* ``channels``: per channel ``enabled``. **voice is off unless the business switches it
  on** (calls are placed by apps/channels' provider; a business without calls must never
  get a call step); the other channels default on. Only steps PINNED to a channel
  (``ProgramStep.channel``) consult it: the step is skipped ``channel_disabled``. The
  ordinary dispatch ladder does not consult it yet.
* ``attendance_call_after_minutes``: delay between the attendance question and the
  follow-up call when no reply came (default 60, 5-1440), frozen when an appointment's
  steps are planned.
* ``daily_cap_per_person`` (N2): how many notices one person may get per day before
  OPTIONAL steps yield (default 5 = the escalation fatigue default, 1-20). Mandatory
  steps and ordinary tasks are never held back by it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import cast

from request_engine.modules.communications.domain.errors import CommunicationsError
from request_engine.modules.communications.domain.escalation_policy import (
    DEFAULT_MAX_CONTACTS_PER_SUBJECT_PER_DAY,
)
from request_engine.modules.communications.domain.purpose_catalog import (
    ALL_CHANNELS,
    PURPOSES_BY_KEY,
    PurposeCategory,
)

DEFAULT_OFF_CHANNELS = frozenset({"voice"})
DEFAULT_ATTENDANCE_CALL_AFTER_MINUTES = 60
MIN_CALL_AFTER_MINUTES = 5
MAX_CALL_AFTER_MINUTES = 1440
MIN_DAILY_CAP = 1
MAX_DAILY_CAP = 20


class DeliverySettingsInvalid(CommunicationsError):
    """The settings document is outside its closed shape."""


def _default_channels() -> Mapping[str, bool]:
    return MappingProxyType({key: key not in DEFAULT_OFF_CHANNELS for key in ALL_CHANNELS})


@dataclass(frozen=True, slots=True)
class SenderRule:
    """N3: category OR purpose -> an opaque sender reference owned by apps/channels (an
    inbox or connection id); the engine stores and forwards it, never interprets it."""

    category: str | None
    purpose: str | None
    sender_hint: str

    def as_data(self) -> dict[str, object]:
        return {"category": self.category, "purpose": self.purpose, "sender_hint": self.sender_hint}


@dataclass(frozen=True, slots=True)
class DeliverySettings:
    channels: Mapping[str, bool] = field(default_factory=_default_channels)
    attendance_call_after_minutes: int = DEFAULT_ATTENDANCE_CALL_AFTER_MINUTES
    daily_cap_per_person: int = DEFAULT_MAX_CONTACTS_PER_SUBJECT_PER_DAY
    senders: tuple[SenderRule, ...] = ()

    def sender_for(self, purpose: str) -> str | None:
        """The business's sender for a purpose: a purpose rule wins over its category
        rule; None = apps/channels keeps its own rule (last number that spoke)."""

        spec = PURPOSES_BY_KEY.get(purpose)
        category = spec.category.value if spec is not None else None
        by_category: str | None = None
        for rule in self.senders:
            if rule.purpose == purpose:
                return rule.sender_hint
            if rule.purpose is None and rule.category == category:
                by_category = rule.sender_hint
        return by_category

    def channel_enabled(self, channel: str) -> bool:
        return self.channels.get(channel, channel not in DEFAULT_OFF_CHANNELS)

    def as_data(self) -> dict[str, object]:
        return {
            "channels": {key: {"enabled": self.channel_enabled(key)} for key in ALL_CHANNELS},
            "attendance_call_after_minutes": self.attendance_call_after_minutes,
            "daily_cap_per_person": self.daily_cap_per_person,
            "senders": [rule.as_data() for rule in self.senders],
        }


DEFAULT_DELIVERY_SETTINGS = DeliverySettings()


def build_delivery_settings(
    *,
    channels: Mapping[str, bool],
    attendance_call_after_minutes: int | None,
    daily_cap_per_person: int | None = None,
    senders: tuple[SenderRule, ...] = (),
) -> DeliverySettings:
    """Validate a replacement (channels not named keep their default)."""

    unknown = set(channels) - set(ALL_CHANNELS)
    if unknown:
        raise DeliverySettingsInvalid(f"unknown channel: {sorted(unknown)[0]}")
    after = (
        DEFAULT_ATTENDANCE_CALL_AFTER_MINUTES
        if attendance_call_after_minutes is None
        else attendance_call_after_minutes
    )
    if not MIN_CALL_AFTER_MINUTES <= after <= MAX_CALL_AFTER_MINUTES:
        raise DeliverySettingsInvalid("attendance_call_after_minutes must be 5-1440")
    cap = (
        DEFAULT_MAX_CONTACTS_PER_SUBJECT_PER_DAY
        if daily_cap_per_person is None
        else (daily_cap_per_person)
    )
    if not MIN_DAILY_CAP <= cap <= MAX_DAILY_CAP:
        raise DeliverySettingsInvalid("daily_cap_per_person must be 1-20")
    merged = {key: channels.get(key, key not in DEFAULT_OFF_CHANNELS) for key in ALL_CHANNELS}
    return DeliverySettings(MappingProxyType(merged), after, cap, _valid_senders(senders))


def delivery_settings_from_data(data: object) -> DeliverySettings:
    """Inverse of ``DeliverySettings.as_data`` (stored document)."""

    if not isinstance(data, dict):
        raise DeliverySettingsInvalid("stored delivery settings must be an object")
    document = cast(dict[str, object], data)
    raw_channels = document.get("channels", {})
    channels: dict[str, bool] = {}
    if isinstance(raw_channels, dict):
        for key, value in cast(dict[str, object], raw_channels).items():
            if isinstance(value, dict):
                enabled = cast(dict[str, object], value).get("enabled")
                if isinstance(enabled, bool):
                    channels[key] = enabled
    after = document.get("attendance_call_after_minutes")
    cap = document.get("daily_cap_per_person")
    return build_delivery_settings(
        channels={key: value for key, value in channels.items() if key in ALL_CHANNELS},
        attendance_call_after_minutes=after if isinstance(after, int) else None,
        daily_cap_per_person=cap if isinstance(cap, int) else None,
        senders=_senders_from_data(document.get("senders", [])),
    )


MAX_SENDER_RULES = 32
MAX_SENDER_HINT_LENGTH = 128
_CATEGORIES = frozenset(item.value for item in PurposeCategory)


def _valid_senders(rules: tuple[SenderRule, ...]) -> tuple[SenderRule, ...]:
    if len(rules) > MAX_SENDER_RULES:
        raise DeliverySettingsInvalid(f"at most {MAX_SENDER_RULES} sender rules")
    seen: set[tuple[str | None, str | None]] = set()
    for rule in rules:
        if (rule.category is None) == (rule.purpose is None):
            raise DeliverySettingsInvalid("a sender rule names exactly one category or purpose")
        if rule.category is not None and rule.category not in _CATEGORIES:
            raise DeliverySettingsInvalid(f"unknown category: {rule.category}")
        if rule.purpose is not None and rule.purpose not in PURPOSES_BY_KEY:
            raise DeliverySettingsInvalid(f"unknown purpose: {rule.purpose}")
        hint = rule.sender_hint
        if not 1 <= len(hint) <= MAX_SENDER_HINT_LENGTH or not hint.isprintable():
            raise DeliverySettingsInvalid("sender_hint must be 1-128 printable characters")
        key = (rule.category, rule.purpose)
        if key in seen:
            raise DeliverySettingsInvalid("one sender rule per category or purpose")
        seen.add(key)
    return rules


def _senders_from_data(raw: object) -> tuple[SenderRule, ...]:
    if not isinstance(raw, list):
        return ()
    rules: list[SenderRule] = []
    for item in cast(list[object], raw):
        if not isinstance(item, dict):
            continue
        entry = cast(dict[str, object], item)
        category, purpose, hint = (
            entry.get("category"),
            entry.get("purpose"),
            entry.get("sender_hint"),
        )
        if isinstance(hint, str):
            rules.append(
                SenderRule(
                    category if isinstance(category, str) else None,
                    purpose if isinstance(purpose, str) else None,
                    hint,
                )
            )
    return tuple(rules)
