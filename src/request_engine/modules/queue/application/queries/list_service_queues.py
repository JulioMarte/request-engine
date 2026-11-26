from dataclasses import dataclass
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class ServiceQueueSummary:
    id: UUID
    queue_key: str
    display_name: str
    location_id: UUID | None
    offering_id: UUID | None
    active: bool
    resource_id: UUID | None = None
    display_code: str | None = None
    room_label: str | None = None
    ticket_numbering: str = "per_session"
    display_names: str = "none"


class ServiceQueueCatalogReader(Protocol):
    async def list_service_queues(
        self,
        organization_id: UUID,
        *,
        active_only: bool = True,
    ) -> tuple[ServiceQueueSummary, ...]: ...


async def list_service_queues(
    reader: ServiceQueueCatalogReader,
    *,
    organization_id: UUID,
    active_only: bool = True,
) -> tuple[ServiceQueueSummary, ...]:
    return await reader.list_service_queues(organization_id, active_only=active_only)
