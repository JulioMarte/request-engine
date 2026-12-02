"""Organization quiet hours for patient-facing notices (configure + read)."""

from dataclasses import dataclass
from datetime import time
from typing import Protocol
from uuid import UUID

from request_engine.modules.communications.domain.quiet_hours import (
    DEFAULT_QUIET_END,
    DEFAULT_QUIET_START,
    QuietWindow,
    valid_timezone,
)


@dataclass(frozen=True, slots=True)
class SetQuietHoursCommand:
    organization_id: UUID
    principal_id: UUID
    authority_party_id: UUID
    enabled: bool
    local_start: time
    local_end: time
    # IANA zone used only for tasks that carry no timezone of their own.
    timezone: str | None
    expected_revision: int
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class QuietHoursQuery:
    organization_id: UUID
    principal_id: UUID
    authority_party_id: UUID


@dataclass(frozen=True, slots=True)
class QuietHoursState:
    configured: bool
    enabled: bool
    local_start: time
    local_end: time
    timezone: str | None
    revision: int


DEFAULT_QUIET_HOURS = QuietHoursState(
    configured=False,
    enabled=True,
    local_start=DEFAULT_QUIET_START,
    local_end=DEFAULT_QUIET_END,
    timezone=None,
    revision=0,
)


class SetQuietHoursHandler(Protocol):
    async def set_quiet_hours(self, command: SetQuietHoursCommand) -> QuietHoursState: ...


class QuietHoursReader(Protocol):
    async def read_quiet_hours(self, query: QuietHoursQuery) -> QuietHoursState: ...


async def set_quiet_hours(
    handler: SetQuietHoursHandler, command: SetQuietHoursCommand
) -> QuietHoursState:
    if not command.idempotency_key:
        raise ValueError("idempotency_key is required")
    if command.expected_revision < 0:
        raise ValueError("expected_revision must not be negative")
    QuietWindow(command.local_start, command.local_end)
    if command.timezone is not None and not valid_timezone(command.timezone):
        raise ValueError("timezone must be an IANA time zone name")
    return await handler.set_quiet_hours(command)
