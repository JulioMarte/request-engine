"""A business's delivery settings (channels it uses, call delay; senders in N3)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.communications.domain.delivery_settings import (
    DeliverySettings,
    SenderRule,
    build_delivery_settings,
)


@dataclass(frozen=True, slots=True)
class ReplaceDeliverySettingsCommand:
    organization_id: UUID
    principal_id: UUID
    authority_party_id: UUID
    channels: Mapping[str, bool]
    attendance_call_after_minutes: int | None
    daily_cap_per_person: int | None
    senders: tuple[SenderRule, ...]
    expected_revision: int
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class DeliverySettingsQuery:
    organization_id: UUID
    principal_id: UUID
    authority_party_id: UUID


@dataclass(frozen=True, slots=True)
class DeliverySettingsState:
    configured: bool
    settings: DeliverySettings
    revision: int


class DeliverySettingsHandler(Protocol):
    async def replace_delivery_settings(
        self, command: ReplaceDeliverySettingsCommand, settings: DeliverySettings
    ) -> DeliverySettingsState: ...

    async def read_delivery_settings(
        self, query: DeliverySettingsQuery
    ) -> DeliverySettingsState: ...


async def replace_delivery_settings(
    handler: DeliverySettingsHandler, command: ReplaceDeliverySettingsCommand
) -> DeliverySettingsState:
    if not command.idempotency_key:
        raise ValueError("idempotency_key is required")
    if command.expected_revision < 0:
        raise ValueError("expected_revision must not be negative")
    settings = build_delivery_settings(
        channels=command.channels,
        attendance_call_after_minutes=command.attendance_call_after_minutes,
        daily_cap_per_person=command.daily_cap_per_person,
        senders=command.senders,
    )
    return await handler.replace_delivery_settings(command, settings)
