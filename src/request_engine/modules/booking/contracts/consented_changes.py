"""Booking surface for an appointment change the holder consented to.

The Requests module records a change a third party asked for and the holder's
answer. Booking stays the owner of the Reservation mutation: this port executes
the ordinary cancel/reschedule command in Booking's own transaction, with the
holder's authority resolved from the holder's attested contact point (S4), never
with the operator override.
"""

from dataclasses import dataclass
from datetime import date, datetime, time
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
    offering_key: str = ""
    offering_display_name: str = ""
    location_timezone: str | None = None


def desired_local_parameters(local_date: date, local_time: time) -> dict[str, object]:
    """Reschedule parameters resolved when the holder accepts (E3), not when asked."""

    return {
        "desired_local_date": local_date.isoformat(),
        "desired_local_time": local_time.strftime("%H:%M"),
    }


@dataclass(frozen=True, slots=True)
class ConsentedChange:
    """One holder-consented change.

    ``parameters`` is the opaque, JSON-safe value returned by
    ``prepare_reschedule_parameters`` or ``desired_local_parameters`` (empty for a
    cancellation); callers store it without interpreting it.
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

    async def find_holder_targets(
        self,
        organization_id: UUID,
        holder_party_id: UUID,
        local_date: date,
        offering_key: str | None,
    ) -> tuple[ConsentTarget, ...]:
        """Upcoming confirmed Reservations of the holder on that local date (E3)."""
        ...

    async def execute_consented_change(self, change: ConsentedChange) -> Reservation: ...
