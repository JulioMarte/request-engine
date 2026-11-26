from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID


@dataclass(frozen=True, slots=True)
class LiveQueueEntry:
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


@dataclass(frozen=True, slots=True)
class StaffQueueEntry:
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
    ticket_number: int | None = None
    service_date: date | None = None
    passed_while_remote_at: datetime | None = None
    joined_via: str | None = None
    priority: str = "none"
    priority_reason: str | None = None
    order_position: int | None = None
    # ADR 0030: the session (tanda) of the turn; numbers restart per session.
    queue_session_id: UUID | None = None
    session_display_name: str | None = None
    # Likely call time of a waiting turn (the patient's estimator); null without a pace.
    estimated_call_at: datetime | None = None
    # Waiting-room screen: the queue's letter(s) and the number («B7»).
    ticket_code: str | None = None


@dataclass(frozen=True, slots=True)
class StaffQueueHistoryPage:
    entries: tuple[StaffQueueEntry, ...]
    next_cursor: UUID | None


@dataclass(frozen=True, slots=True)
class WorkloadClassification:
    id: UUID
    workload_key: str
    display_name: str
    active: bool
    revision: int
