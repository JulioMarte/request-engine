from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from request_engine.modules.queue.contracts.live_queue import (
    LiveQueueEntry,
    WorkloadClassification,
)


@dataclass(frozen=True, slots=True)
class CheckInCommand:
    organization_id: UUID
    principal_id: UUID
    queue_id: UUID
    subject_party_id: UUID
    idempotency_key: str
    reservation_id: UUID | None = None
    offering_id: UUID | None = None
    expected_workload_classification_id: UUID | None = None
    # F7g: a desk admission may carry a closed priority kind (e.g. a visitador médico
    # who arrived without an appointment); requires queue.set_priority.
    priority: str | None = None
    priority_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ClassifyExpectedWorkloadCommand:
    organization_id: UUID
    principal_id: UUID
    queue_entry_id: UUID
    expected_revision: int
    expected_workload_classification_id: UUID | None
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class MarkNoShowCommand:
    organization_id: UUID
    principal_id: UUID
    queue_entry_id: UUID
    expected_revision: int
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class CreateWorkloadClassificationCommand:
    organization_id: UUID
    principal_id: UUID
    workload_key: str
    display_name: str
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class UpdateWorkloadClassificationCommand:
    organization_id: UUID
    principal_id: UUID
    workload_id: UUID
    display_name: str
    expected_revision: int
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class DeactivateWorkloadClassificationCommand:
    organization_id: UUID
    principal_id: UUID
    workload_id: UUID
    expected_revision: int
    idempotency_key: str


class LiveQueueExecutor(Protocol):
    async def check_in(self, command: CheckInCommand) -> LiveQueueEntry: ...
    async def classify_expected_workload(
        self, command: ClassifyExpectedWorkloadCommand
    ) -> LiveQueueEntry: ...
    async def mark_no_show(self, command: MarkNoShowCommand) -> LiveQueueEntry: ...
    async def create_workload(
        self, command: CreateWorkloadClassificationCommand
    ) -> WorkloadClassification: ...
    async def update_workload(
        self, command: UpdateWorkloadClassificationCommand
    ) -> WorkloadClassification: ...
    async def deactivate_workload(
        self, command: DeactivateWorkloadClassificationCommand
    ) -> WorkloadClassification: ...
