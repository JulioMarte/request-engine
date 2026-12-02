from typing import Protocol
from uuid import UUID

from request_engine.modules.queue.contracts.turns import QueueTicket
from request_engine.platform.security.inbound_contact import InboundContact


class TurnTicketReader(Protocol):
    async def ticket(
        self,
        organization_id: UUID,
        principal_id: UUID,
        queue_entry_id: UUID,
        *,
        allow_subject_override: bool,
        inbound_contact: InboundContact | None,
    ) -> QueueTicket: ...

    async def holder_tickets(
        self, organization_id: UUID, sender: InboundContact
    ) -> tuple[QueueTicket, ...]: ...
