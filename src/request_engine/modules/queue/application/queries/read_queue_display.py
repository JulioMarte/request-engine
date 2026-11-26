"""The waiting-room display projection of one queue (``queue_display_read``).

What a screen in the room may show: ticket codes, the room, today's counts and start,
and a short name only when the business chose it. Never a full name, phone, document,
reason or priority kind (plan ``pantalla-de-sala-de-espera.md`` §13.4).
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class DisplayCalledTurn:
    ticket_code: str
    called_at: datetime
    room_label: str | None
    short_name: str | None


@dataclass(frozen=True, slots=True)
class DisplayNextTurn:
    ticket_code: str
    short_name: str | None


@dataclass(frozen=True, slots=True)
class QueueDisplay:
    queue_id: UUID
    display_name: str
    display_code: str | None
    room_label: str | None
    resource_display_name: str | None
    location_name: str | None
    timezone: str
    service_date: date
    open: bool
    starts_at: datetime | None
    delay_starts_at: datetime | None
    called: tuple[DisplayCalledTurn, ...]
    next: tuple[DisplayNextTurn, ...]
    waiting_count: int
    in_service_count: int
    served_count: int
    generated_at: datetime


class QueueDisplayReader(Protocol):
    async def queue_display(self, organization_id: UUID, queue_id: UUID) -> QueueDisplay:
        """Raises ``QueueNotFound`` for an unknown or another tenant's queue."""
        ...
