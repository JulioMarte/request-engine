"""Replace a queue's waiting-room screen settings (``queue_display_settings_set``).

Full replacement of the five settings (doctor ``resource_id``, ``display_code``,
``room_label``, ``ticket_numbering``, ``display_names``) under an expected queue
revision. Configuration only: no turn changes; ``ticket_numbering`` governs the
numbers given from now on.
"""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.queue.domain.display import QueueDisplaySettings


@dataclass(frozen=True, slots=True)
class SetQueueDisplaySettingsCommand:
    organization_id: UUID
    principal_id: UUID
    authority_party_id: UUID
    queue_id: UUID
    expected_revision: int
    resource_id: UUID | None
    settings: QueueDisplaySettings
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class QueueDisplaySettingsState:
    queue_id: UUID
    resource_id: UUID | None
    display_code: str | None
    room_label: str | None
    ticket_numbering: str
    display_names: str
    active: bool
    revision: int


class SetQueueDisplaySettingsHandler(Protocol):
    async def set_queue_display_settings(
        self, command: SetQueueDisplaySettingsCommand
    ) -> QueueDisplaySettingsState: ...


async def set_queue_display_settings(
    handler: SetQueueDisplaySettingsHandler,
    command: SetQueueDisplaySettingsCommand,
) -> QueueDisplaySettingsState:
    if not command.idempotency_key:
        raise ValueError("idempotency_key is required")
    if command.expected_revision <= 0:
        raise ValueError("expected_revision must be positive")
    return await handler.set_queue_display_settings(command)
