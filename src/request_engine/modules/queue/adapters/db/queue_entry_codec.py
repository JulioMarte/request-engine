from datetime import date, datetime
from typing import cast
from uuid import UUID

from sqlalchemy.engine import RowMapping

from request_engine.modules.queue.contracts.service_queue import QueueEntry, QueueEntryStatus

# Columns every QueueEntry-returning statement selects/returns.
QUEUE_ENTRY_COLUMNS = (
    "id, service_queue_id, subject_party_id, status, admitted_at, called_at, revision, "
    "ticket_number, service_date, arrived_at, queue_session_id"
)


def queue_entry_from_row(row: RowMapping) -> QueueEntry:
    """Map the stable queue-entry persistence projection into the module contract."""

    return QueueEntry(
        id=cast(UUID, row["id"]),
        queue_id=cast(UUID, row["service_queue_id"]),
        subject_party_id=cast(UUID, row["subject_party_id"]),
        status=QueueEntryStatus(cast(str, row["status"])),
        admitted_at=cast(datetime, row["admitted_at"]),
        called_at=cast(datetime | None, row["called_at"]),
        revision=cast(int, row["revision"]),
        ticket_number=cast(int | None, row.get("ticket_number")),
        service_date=cast(date | None, row.get("service_date")),
        present=row.get("arrived_at", True) is not None,
        queue_session_id=cast(UUID | None, row.get("queue_session_id")),
    )


def queue_entry_to_json(entry: QueueEntry) -> dict[str, object]:
    """Serialize a QueueEntry for deterministic idempotency replay storage."""

    return {
        "id": str(entry.id),
        "queue_id": str(entry.queue_id),
        "subject_party_id": str(entry.subject_party_id),
        "status": entry.status.value,
        "admitted_at": entry.admitted_at.isoformat(),
        "called_at": entry.called_at.isoformat() if entry.called_at else None,
        "revision": entry.revision,
        "ticket_number": entry.ticket_number,
        "service_date": entry.service_date.isoformat() if entry.service_date else None,
        "present": entry.present,
        "queue_session_id": str(entry.queue_session_id) if entry.queue_session_id else None,
    }


def queue_entry_from_json(data: dict[str, object]) -> QueueEntry:
    """Restore a QueueEntry from a completed idempotency result."""

    called_at = cast(str | None, data["called_at"])
    service_date = cast(str | None, data.get("service_date"))
    session_id = cast(str | None, data.get("queue_session_id"))
    return QueueEntry(
        id=UUID(cast(str, data["id"])),
        queue_id=UUID(cast(str, data["queue_id"])),
        subject_party_id=UUID(cast(str, data["subject_party_id"])),
        status=QueueEntryStatus(cast(str, data["status"])),
        admitted_at=datetime.fromisoformat(cast(str, data["admitted_at"])),
        called_at=datetime.fromisoformat(called_at) if called_at else None,
        revision=cast(int, data["revision"]),
        ticket_number=cast(int | None, data.get("ticket_number")),
        service_date=date.fromisoformat(service_date) if service_date else None,
        present=cast(bool, data.get("present", True)),
        queue_session_id=UUID(session_id) if session_id else None,
    )
