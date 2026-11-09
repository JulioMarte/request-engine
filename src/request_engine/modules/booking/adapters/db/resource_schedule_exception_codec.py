from datetime import datetime
from typing import cast
from uuid import UUID

from request_engine.modules.booking.application.commands.set_resource_schedule_exception import (
    ResourceScheduleExceptionState,
    SetResourceScheduleExceptionCommand,
)
from request_engine.modules.catalog.contracts.patient_reasons import (
    PatientReasonCode,
    is_patient_reason,
)


def command_payload(
    command: SetResourceScheduleExceptionCommand,
    *,
    start_at: datetime,
    end_at: datetime,
) -> dict[str, object]:
    return {
        "authority_party_id": command.authority_party_id,
        "resource_id": command.resource_id,
        "exception_id": command.exception_id,
        "start_at": start_at,
        "end_at": end_at,
        "exception_kind": command.exception_kind,
        "reason": command.reason,
        "active": command.active,
        "expected_resource_availability_revision": (
            command.expected_resource_availability_revision
        ),
        # Only when given, so receipts recorded before the field keep matching.
        **({"patient_reason": command.patient_reason} if command.patient_reason else {}),
    }


def closure_payload(
    command: SetResourceScheduleExceptionCommand,
    *,
    exception_id: UUID,
    start_at: datetime,
    end_at: datetime,
) -> dict[str, object]:
    """PII-free ``booking.resource_unavailable.v1`` payload (no free-text reason)."""

    payload: dict[str, object] = {
        "resource_id": str(command.resource_id),
        "exception_id": str(exception_id),
        "start_at": start_at.isoformat(),
        "end_at": end_at.isoformat(),
    }
    if command.patient_reason is not None:
        payload["patient_reason"] = command.patient_reason
    return payload


def make_state(
    command: SetResourceScheduleExceptionCommand,
    *,
    exception_id: UUID,
    start_at: datetime,
    end_at: datetime,
    resource_availability_revision: int,
) -> ResourceScheduleExceptionState:
    return ResourceScheduleExceptionState(
        exception_id=exception_id,
        resource_id=command.resource_id,
        start_at=start_at,
        end_at=end_at,
        exception_kind=command.exception_kind,
        reason=command.reason,
        resource_availability_revision=resource_availability_revision,
        active=command.active,
        patient_reason=command.patient_reason,
    )


def to_json(state: ResourceScheduleExceptionState) -> dict[str, object]:
    return {
        "exception_id": str(state.exception_id),
        "resource_id": str(state.resource_id),
        "start_at": state.start_at.isoformat(),
        "end_at": state.end_at.isoformat(),
        "exception_kind": state.exception_kind,
        "reason": state.reason,
        "resource_availability_revision": state.resource_availability_revision,
        "active": state.active,
        "patient_reason": state.patient_reason,
    }


def from_json(value: dict[str, object]) -> ResourceScheduleExceptionState:
    kind = cast(str, value["exception_kind"])
    if kind not in ("available", "unavailable"):
        raise ValueError("stored exception_kind is invalid")
    return ResourceScheduleExceptionState(
        exception_id=UUID(cast(str, value["exception_id"])),
        resource_id=UUID(cast(str, value["resource_id"])),
        start_at=datetime.fromisoformat(cast(str, value["start_at"])),
        end_at=datetime.fromisoformat(cast(str, value["end_at"])),
        exception_kind=kind,
        reason=cast(str | None, value.get("reason")),
        resource_availability_revision=cast(int, value["resource_availability_revision"]),
        # Receipts written before migration 0004 carried no ``active`` field.
        active=cast(bool, value.get("active", True)),
        patient_reason=_stored_patient_reason(value.get("patient_reason")),
    )


def _stored_patient_reason(value: object) -> PatientReasonCode | None:
    if value is None:
        return None
    if not is_patient_reason(value):
        raise ValueError("stored patient_reason is invalid")
    return value
