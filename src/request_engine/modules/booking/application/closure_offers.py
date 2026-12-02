"""Closure offers (T4): commands and read shapes.

Owner decision 2026-11-10 (request-engine-app/docs/planes/
datos-entre-clinicas-terceros-avisos-y-agente-de-equipo.md §4): only the owner/admin
side and the panel start the mass offer; the patient assistant only answers for the
patient (accept one held time, or none) with the patient's own authority.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from request_engine.modules.booking.contracts.appointments import Reservation
from request_engine.platform.security.inbound_contact import InboundContact

ClosureKind = Literal["location_closed", "resource_unavailable"]
Resolution = Literal["rescheduled", "cancelled", "unreachable", "kept", "other"]
DEFAULT_HOLD_HOURS = 12


@dataclass(frozen=True, slots=True)
class StartClosureOffersCommand:
    organization_id: UUID
    principal_id: UUID
    idempotency_key: str
    closure_kind: ClosureKind
    closure_id: UUID
    # Required for an AGENT (the owner's bot acts for the business Party it represents).
    authority_party_id: UUID | None
    is_agent: bool
    hold_hours: int = DEFAULT_HOLD_HOURS
    answer_minutes: int | None = None
    patient_reason: str | None = None


@dataclass(frozen=True, slots=True)
class AnswerClosureOfferCommand:
    organization_id: UUID
    principal_id: UUID
    reservation_id: UUID
    expected_revision: int
    idempotency_key: str
    # None = «ninguna me sirve» (decline); 1..3 = take that held time.
    slot: int | None
    allow_subject_override: bool = False
    inbound_contact: InboundContact | None = None


@dataclass(frozen=True, slots=True)
class ResolveClosureOfferCommand:
    organization_id: UUID
    principal_id: UUID
    item_id: UUID
    expected_revision: int
    idempotency_key: str
    resolution: Resolution
    note: str | None = None


@dataclass(frozen=True, slots=True)
class StopClosureOffersCommand:
    organization_id: UUID
    principal_id: UUID
    run_id: UUID
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class ClosureOfferSlot:
    slot: int
    start_at: datetime
    end_at: datetime
    status: str


@dataclass(frozen=True, slots=True)
class ClosureOfferCounts:
    total: int
    queued: int
    sent: int
    delivered: int
    answered: int
    moved: int
    declined: int
    call_list: int
    resolved: int
    skipped: int


@dataclass(frozen=True, slots=True)
class ClosureOfferRun:
    id: UUID
    revision: int
    closure_kind: str
    closure_id: UUID
    location_id: UUID | None
    resource_id: UUID | None
    closure_start_at: datetime
    closure_end_at: datetime
    patient_reason: str | None
    hold_hours: int
    answer_minutes: int | None
    status: str
    stop_reason: str | None
    triggered_by_principal_id: UUID
    created_at: datetime
    next_send_at: datetime | None
    counts: ClosureOfferCounts


@dataclass(frozen=True, slots=True)
class ClosureOfferItem:
    id: UUID
    revision: int
    run_id: UUID
    reservation_id: UUID
    subject_party_id: UUID
    subject_display_name: str
    contact_value: str | None
    original_start_at: datetime
    status: str
    call_reason: str | None
    send_at: datetime
    offered_at: datetime | None
    answer_due_at: datetime | None
    holds_expire_at: datetime | None
    delivered_at: datetime | None
    delivery_failed_at: datetime | None
    answered_at: datetime | None
    moved_to_start_at: datetime | None
    resolution: str | None
    resolution_note: str | None
    resolved_at: datetime | None
    # The CommunicationTask of the notice (channels keeps delivery/read per task id).
    notice_task_id: UUID | None
    slots: tuple[ClosureOfferSlot, ...]


@dataclass(frozen=True, slots=True)
class PatientClosureOffer:
    """What the patient (or staff for them) may answer; no other patient's data."""

    item_id: UUID
    reservation_id: UUID
    status: str
    closure_start_at: datetime
    closure_end_at: datetime
    patient_reason: str | None
    answer_due_at: datetime | None
    holds_expire_at: datetime | None
    slots: tuple[ClosureOfferSlot, ...]


class ClosureOfferCommands(Protocol):
    async def start(self, command: StartClosureOffersCommand) -> tuple[ClosureOfferRun, bool]: ...

    async def answer(self, command: AnswerClosureOfferCommand) -> Reservation | None: ...

    async def resolve(self, command: ResolveClosureOfferCommand) -> ClosureOfferItem: ...

    async def stop(self, command: StopClosureOffersCommand) -> ClosureOfferRun: ...


class ClosureOfferReader(Protocol):
    async def list_runs(
        self, organization_id: UUID, *, limit: int
    ) -> tuple[ClosureOfferRun, ...]: ...

    async def read_run(
        self, organization_id: UUID, run_id: UUID
    ) -> tuple[ClosureOfferRun, tuple[ClosureOfferItem, ...]]: ...

    async def patient_offer(
        self,
        organization_id: UUID,
        *,
        principal_id: UUID,
        reservation_id: UUID,
        allow_subject_override: bool,
        inbound_contact: InboundContact | None,
    ) -> PatientClosureOffer: ...


def notice_dedupe_key(reservation_id: UUID, run_id: UUID) -> str:
    """The Communications dedupe key of an item's notice: one per closure and appointment."""

    return f"reservation:{reservation_id}:closure-offer:{run_id}:v1"
