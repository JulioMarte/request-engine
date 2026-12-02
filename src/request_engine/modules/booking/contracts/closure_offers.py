"""Closure offers (T4): what the worker composition and Communications need from Booking.

Booking owns the run, the per-appointment items, the held alternatives (CapacityHolds)
and every state transition. The worker composition wires the paced send step to
Communications (which writes the patient notice) and routes notice delivery facts back.
Nothing here carries a phone number or a name.
"""

from dataclasses import dataclass
from datetime import datetime, time
from typing import Protocol
from uuid import UUID

CLOSURE_OFFER_SEND_ACTION = "closure_offer.send"
CLOSURE_OFFER_ANSWER_DUE_ACTION = "closure_offer.answer_due"
CLOSURE_OFFER_HOLDS_EXPIRE_ACTION = "closure_offer.holds_expire"
CLOSURE_OFFER_ACTION_VERSION = 1


@dataclass(frozen=True, slots=True)
class HeldAlternative:
    ordinal: int
    start_at: datetime
    end_at: datetime


@dataclass(frozen=True, slots=True)
class ClosureOfferNoticeRequest:
    """One patient notice to write now (the item is already ``offered`` or on the call
    list with ``no_alternatives``)."""

    organization_id: UUID
    run_id: UUID
    item_id: UUID
    reservation_id: UUID
    closure_id: UUID
    closure_start_at: datetime
    closure_end_at: datetime
    patient_reason: str | None
    alternatives: tuple[HeldAlternative, ...]
    holds_expire_at: datetime | None
    answer_due_at: datetime | None


class ClosureOfferWork(Protocol):
    """Booking-owned steps the scheduled/Outbox composition drives."""

    async def prepare_send(
        self, organization_id: UUID, item_id: UUID
    ) -> ClosureOfferNoticeRequest | None:
        """Hold alternatives for a queued item (or re-plan an item whose notice is still
        missing); None when nothing must be written (stopped, skipped, done)."""
        ...

    async def record_notice(
        self, organization_id: UUID, item_id: UUID, task_id: UUID | None
    ) -> None:
        """The notice task (None = no channel could be planned: call list)."""
        ...

    async def answer_due(self, organization_id: UUID, item_id: UUID) -> None: ...

    async def holds_expire(self, organization_id: UUID, item_id: UUID) -> None: ...

    async def record_delivery(
        self, organization_id: UUID, task_id: UUID, *, delivered: bool
    ) -> None: ...

    async def enrolled_reservations(
        self, organization_id: UUID, closure_id: UUID
    ) -> frozenset[UUID]:
        """Reservations a closure offer run covers (the generic day_closed notice skips
        them: one notice per closure and appointment)."""
        ...


class WhatsAppWarningProbe(Protocol):
    """Communications tells whether a WhatsApp send of the organization reported a
    number warning (463/475) since an instant: mass sending stops on the first one."""

    async def whatsapp_warning_since(self, organization_id: UUID, since: datetime) -> bool: ...


@dataclass(frozen=True, slots=True)
class NightHours:
    """The organization's night on a local wall clock (its quiet hours)."""

    start: time
    end: time
    # The organization's own timezone for the window, when it set one.
    timezone: str | None


class NightHoursSource(Protocol):
    """Communications tells the organization's quiet hours (None = turned off), so a hold
    deadline never falls while the patient sleeps (``domain/closure_hold_deadline``)."""

    async def night_hours(self, organization_id: UUID) -> NightHours | None: ...
