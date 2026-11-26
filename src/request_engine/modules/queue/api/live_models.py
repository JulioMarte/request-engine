from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.queue.contracts.live_queue import LiveQueueEntry, StaffQueueEntry


class CheckInBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject_party_id: UUID
    reservation_id: UUID | None = Field(
        default=None,
        description=(
            "The appointment being checked in: confirmed, of this subject, at the queue's "
            "location/offering, not served, and of today in the queue's timezone (early or "
            "late the same day is fine). An appointment of another day is 409 "
            "reservation_not_today (details: reservation_local_date, service_date) and "
            "nothing is written. Omit for a walk-in."
        ),
    )
    offering_id: UUID | None = None
    expected_workload_classification_id: UUID | None = None
    priority: Literal["none", "urgent", "preferential", "visitor"] | None = Field(
        default=None,
        description=(
            "Optional closed priority kind of the new turn (F7g; e.g. visitor for a "
            "visitador médico who arrived without an appointment). Requires "
            "queue.set_priority; omitted = no priority fact."
        ),
    )
    priority_reason: str | None = Field(default=None, min_length=1, max_length=250)


class ClassifyExpectedWorkloadBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(gt=0)
    expected_workload_classification_id: UUID | None


class MarkNoShowBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(gt=0)


class LiveQueueEntryView(BaseModel):
    id: UUID
    queue_id: UUID
    subject_party_id: UUID
    reservation_id: UUID | None
    offering_id: UUID | None
    status: str
    arrived_at: datetime | None
    admitted_at: datetime
    called_at: datetime | None
    expected_workload_classification_id: UUID | None
    revision: int
    ticket_number: int | None = None
    service_date: date | None = None

    @classmethod
    def from_contract(cls, item: LiveQueueEntry) -> "LiveQueueEntryView":
        return cls(
            id=item.id,
            queue_id=item.queue_id,
            subject_party_id=item.subject_party_id,
            reservation_id=item.reservation_id,
            offering_id=item.offering_id,
            status=item.status,
            arrived_at=item.arrived_at,
            admitted_at=item.admitted_at,
            called_at=item.called_at,
            expected_workload_classification_id=item.expected_workload_classification_id,
            revision=item.revision,
            ticket_number=item.ticket_number,
            service_date=item.service_date,
        )


class StaffQueueEntryView(BaseModel):
    queue_entry_id: UUID
    queue_id: UUID
    subject_party_id: UUID
    subject_display_name: str
    reservation_id: UUID | None
    status: str
    scheduled_at: datetime | None
    arrived_at: datetime | None
    admitted_at: datetime
    called_at: datetime | None
    expected_workload_key: str | None
    service_session_id: UUID | None
    service_status: str | None
    actual_resource_id: UUID | None
    actual_location_id: UUID | None
    actual_workload_key: str | None
    service_started_at: datetime | None
    service_completed_at: datetime | None
    recall_eligible: bool
    recall_hold_id: UUID | None
    recall_hold_kind: str | None
    recall_hold_until_at: datetime | None
    recall_hold_event_key: str | None
    recall_hold_reason: str | None
    active_skip_reason: str | None
    queue_revision: int
    service_revision: int | None
    ticket_number: int | None = Field(
        default=None, description="Readable turn number of the service day (1..n)."
    )
    service_date: date | None = None
    present: bool = Field(
        default=True,
        description="False while a remote turn (taken by WhatsApp) has not arrived.",
    )
    passed_while_remote_at: datetime | None = Field(
        default=None,
        description="When a call passed over this remote turn; it keeps its place on arrival.",
    )
    joined_via: str | None = Field(default=None, description="staff, agent or self")
    priority: Literal["none", "urgent", "preferential", "visitor"] = Field(
        default="none", description="Closed priority kind (latest desk fact, F7g)."
    )
    priority_reason: str | None = None
    order_position: int | None = Field(
        default=None,
        description=(
            "1-based calling position of a waiting turn of the listed day (the order call_next "
            "uses: priority tiers, visitor spacing, then desk placements); null otherwise. "
            "Rows are listed by admission: sort by this field to show the line."
        ),
    )
    queue_session_id: UUID | None = Field(
        default=None,
        description=(
            "Session (tanda) of the turn (ADR 0030); null = the whole day. Numbers restart "
            "per session: group by this field (two «#1» belong to different sessions)."
        ),
    )
    session_display_name: str | None = Field(
        default=None, description="Name of the session («Mañana», «Tarde»)."
    )
    estimated_call_at: datetime | None = Field(
        default=None,
        description=(
            "Likely call time of a waiting turn, from the same estimator the patient hears "
            "(the whole line ahead at the learned pace; a later session never before it "
            "starts). Null when the turn is not waiting or no pace is known yet."
        ),
    )
    ticket_code: str | None = Field(
        default=None,
        description=(
            "The code the waiting-room screen shows: the queue's letter(s) and ticket_number "
            "(«B7»), or the bare number when the queue has no letter."
        ),
    )

    @classmethod
    def from_contract(cls, item: StaffQueueEntry) -> "StaffQueueEntryView":
        values = {name: getattr(item, name) for name in cls.model_fields if name != "present"}
        return cls(**values, present=item.arrived_at is not None)
