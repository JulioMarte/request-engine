from datetime import datetime
from decimal import Decimal
from typing import Literal, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from request_engine.modules.booking.contracts.appointment_notes import (
    AppointmentNoteSummary,
    LatestAppointmentNote,
)
from request_engine.modules.booking.contracts.appointments import AppointmentSlot, Reservation
from request_engine.modules.booking.contracts.arrival_estimates import ReservationArrivalEstimate
from request_engine.modules.booking.contracts.attendance import ReservationAttendanceState
from request_engine.modules.catalog.contracts.patient_reasons import PatientReasonCode


class AppointmentSlotView(BaseModel):
    option_id: str
    start_at: datetime
    end_at: datetime
    location_id: UUID | None
    planned_duration_minutes: int | None = None
    amount: Decimal | None = None
    currency: str | None = None

    @classmethod
    def from_contract(cls, slot: AppointmentSlot, *, option_id: str) -> "AppointmentSlotView":
        return cls(
            option_id=option_id,
            start_at=slot.start_at,
            end_at=slot.end_at,
            location_id=slot.location_id,
            planned_duration_minutes=slot.planned_duration_minutes,
            amount=slot.amount,
            currency=slot.currency,
        )


class BookAppointmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    option_id: str = Field(min_length=1, max_length=8192)
    subject_party_id: UUID
    origin_request_id: UUID | None = None
    visit_kind: Literal["patient", "medical_visitor"] = Field(
        default="patient",
        description=(
            "medical_visitor: the appointment is for a visitador médico (staff only; with "
            "X-RE-Inbound-Contact → 422 visit_kind_not_allowed). Checked in, it becomes a "
            "visitor turn ordered by the doctor's visitor rule."
        ),
    )


class CancelReservationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(gt=0)
    reason: str | None = Field(
        default=None,
        max_length=1000,
        description="Internal note (audit, staff); never shown to the patient.",
    )
    patient_reason: PatientReasonCode | None = Field(
        default=None,
        description=(
            "Code the patient may be told in the cancellation notice (closed list). "
            "Only for a business cancellation (no X-RE-Inbound-Contact); otherwise 422 "
            "patient_reason_not_applicable."
        ),
    )


class RescheduleReservationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    option_id: str = Field(min_length=1, max_length=8192)
    expected_revision: int = Field(gt=0)
    patient_reason: PatientReasonCode | None = Field(
        default=None,
        description=(
            "Code the patient may be told in the change notice (closed list). Only for "
            "a business reschedule (no X-RE-Inbound-Contact); otherwise 422 "
            "patient_reason_not_applicable."
        ),
    )


class AttendanceResponseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    response: Literal["accepted", "declined"]
    expected_revision: int = Field(gt=0)


class ArrivalEstimateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    estimated_arrival_at: datetime
    expected_revision: int = Field(gt=0)

    @field_validator("estimated_arrival_at")
    @classmethod
    def _require_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            raise ValueError("estimated_arrival_at must include a UTC offset")
        return value


class ArrivalEstimateView(BaseModel):
    reservation_id: UUID
    reservation_revision: int
    estimate_id: UUID
    estimated_arrival_at: datetime
    source_kind: str
    asserted_at: datetime

    @classmethod
    def from_contract(cls, estimate: ReservationArrivalEstimate) -> "ArrivalEstimateView":
        return cls(
            reservation_id=estimate.reservation_id,
            reservation_revision=estimate.reservation_revision,
            estimate_id=estimate.estimate_id,
            estimated_arrival_at=estimate.estimated_arrival_at,
            source_kind=estimate.source_kind.value,
            asserted_at=estimate.asserted_at,
        )


class AttendanceStateView(BaseModel):
    reservation_id: UUID
    reservation_revision: int
    response_status: str
    outcome_status: str
    responded_at: datetime | None
    checked_in_at: datetime | None
    no_show_at: datetime | None

    @classmethod
    def from_contract(cls, state: ReservationAttendanceState) -> "AttendanceStateView":
        return cls(
            reservation_id=state.reservation_id,
            reservation_revision=state.reservation_revision,
            response_status=state.response_status.value,
            outcome_status=state.outcome_status.value,
            responded_at=state.responded_at,
            checked_in_at=state.checked_in_at,
            no_show_at=state.no_show_at,
        )


class ReservationView(BaseModel):
    id: UUID
    offering_version_id: UUID
    subject_party_id: UUID
    location_id: UUID | None
    start_at: datetime
    end_at: datetime
    status: str
    revision: int
    attendance_status: str
    estimated_arrival_at: datetime | None = None
    visit_kind: Literal["patient", "medical_visitor"] = Field(
        default="patient",
        description="Who the appointment is for: a patient or a visitador médico.",
    )

    @classmethod
    def from_contract(cls, reservation: Reservation) -> "ReservationView":
        return cls(
            id=reservation.id,
            offering_version_id=reservation.offering_version_id,
            subject_party_id=reservation.subject_party_id,
            location_id=reservation.location_id,
            start_at=reservation.start_at,
            end_at=reservation.end_at,
            status=reservation.status.value,
            revision=reservation.revision,
            attendance_status=reservation.attendance_status.value,
            estimated_arrival_at=reservation.estimated_arrival_at,
            visit_kind=cast(Literal["patient", "medical_visitor"], reservation.visit_kind),
        )


class LatestAppointmentNoteView(BaseModel):
    excerpt: str
    author_kind: str
    created_at: datetime

    @classmethod
    def from_contract(
        cls, latest: LatestAppointmentNote | None
    ) -> "LatestAppointmentNoteView | None":
        if latest is None:
            return None
        return cls(
            excerpt=latest.excerpt,
            author_kind=latest.author_principal_kind,
            created_at=latest.created_at,
        )


class ReservationReadView(ReservationView):
    """``appointments_read`` result. Note fields are staff-only.

    ``note_count``/``latest_note`` are projected only when the caller also holds
    the staff appointment read ``appointments.day_board``; for a subject-scoped
    caller (a customer reading their own appointment) they are null, because
    notes are internal staff documentation.
    """

    note_count: int | None = None
    latest_note: LatestAppointmentNoteView | None = None

    @classmethod
    def from_read(
        cls, reservation: Reservation, notes: AppointmentNoteSummary | None
    ) -> "ReservationReadView":
        base = ReservationView.from_contract(reservation).model_dump()
        if notes is None:
            return cls(**base)
        return cls(
            **base,
            note_count=notes.note_count,
            latest_note=LatestAppointmentNoteView.from_contract(notes.latest),
        )
