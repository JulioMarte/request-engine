"""Booking surface for an appointment change the holder consented to.

The Requests module records a change a third party asked for and the holder's
answer. Booking stays the owner of the Reservation mutation: this port executes
the ordinary cancel/reschedule command in Booking's own transaction, with the
holder's authority resolved from the holder's attested contact point (S4), never
with the operator override.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from request_engine.modules.booking.contracts.appointments import Reservation
from request_engine.platform.security.inbound_contact import InboundContact


class ConsentedChangeRejected(Exception):
    """Booking refused the change; ``code`` is a stable machine-readable reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ConsentTarget:
    reservation_id: UUID
    subject_party_id: UUID
    status: str
    revision: int
    start_at: datetime


@dataclass(frozen=True, slots=True)
class ConsentedChange:
    """One holder-consented change.

    ``parameters`` is the opaque, JSON-safe value returned by
    ``prepare_reschedule_parameters`` (empty for a cancellation); callers store it
    without interpreting it.
    """

    organization_id: UUID
    principal_id: UUID
    reservation_id: UUID
    expected_revision: int
    holder_contact: InboundContact
    idempotency_key: str
    action: str
    parameters: dict[str, object]
    reason: str | None = None


class ConsentedChangeBookingPort(Protocol):
    async def read_consent_target(
        self, organization_id: UUID, reservation_id: UUID
    ) -> ConsentTarget | None: ...

    def prepare_reschedule_parameters(
        self, organization_id: UUID, option_id: str
    ) -> tuple[dict[str, object], datetime]:
        """Verify an option token now; return storable parameters and the new start."""
        ...

    async def execute_consented_change(self, change: ConsentedChange) -> Reservation: ...
