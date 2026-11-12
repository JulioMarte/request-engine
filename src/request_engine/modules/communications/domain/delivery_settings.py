"""A business's delivery settings: which channels it uses and how (N1, N3).

One revisioned document per organization (``organization_delivery_settings``), absent =
the defaults below. Today:

* ``channels``: per channel ``enabled``. **voice is off unless the business switches it
  on** (calls are placed by apps/channels' provider; a business without calls must never
  get a call step); the other channels default on. Only steps PINNED to a channel
  (``ProgramStep.channel``) consult it: the step is skipped ``channel_disabled``. The
  ordinary dispatch ladder does not consult it yet.
* ``attendance_call_after_minutes``: delay between the attendance question and the
  follow-up call when no reply came (default 60, 5-1440), frozen when an appointment's
  steps are planned.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import cast

from request_engine.modules.communications.domain.purpose_catalog import ALL_CHANNELS

DEFAULT_OFF_CHANNELS = frozenset({"voice"})
DEFAULT_ATTENDANCE_CALL_AFTER_MINUTES = 60
MIN_CALL_AFTER_MINUTES = 5
MAX_CALL_AFTER_MINUTES = 1440


class DeliverySettingsInvalid(ValueError):
    """The settings document is outside its closed shape."""


def _default_channels() -> Mapping[str, bool]:
    return MappingProxyType({key: key not in DEFAULT_OFF_CHANNELS for key in ALL_CHANNELS})


@dataclass(frozen=True, slots=True)
class DeliverySettings:
    channels: Mapping[str, bool] = field(default_factory=_default_channels)
    attendance_call_after_minutes: int = DEFAULT_ATTENDANCE_CALL_AFTER_MINUTES

    def channel_enabled(self, channel: str) -> bool:
        return self.channels.get(channel, channel not in DEFAULT_OFF_CHANNELS)

    def as_data(self) -> dict[str, object]:
        return {
            "channels": {key: {"enabled": self.channel_enabled(key)} for key in ALL_CHANNELS},
            "attendance_call_after_minutes": self.attendance_call_after_minutes,
        }


DEFAULT_DELIVERY_SETTINGS = DeliverySettings()


def build_delivery_settings(
    *, channels: Mapping[str, bool], attendance_call_after_minutes: int | None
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
    merged = {key: channels.get(key, key not in DEFAULT_OFF_CHANNELS) for key in ALL_CHANNELS}
    return DeliverySettings(MappingProxyType(merged), after)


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
    return build_delivery_settings(
        channels={key: value for key, value in channels.items() if key in ALL_CHANNELS},
        attendance_call_after_minutes=after if isinstance(after, int) else None,
    )
