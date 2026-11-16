"""Read a queue's sessions (tandas) and the latest delay of a session day (ADR 0030)."""

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.domain.turn_sessions import QueueSession

SESSION_COLUMNS = (
    "id, service_queue_id, display_name, iso_weekdays, starts_at, ends_at, turn_cap, "
    "remote_opens_at, active, revision"
)


def session_from_row(row: RowMapping) -> QueueSession:
    return QueueSession(
        id=cast(UUID, row["id"]),
        queue_id=cast(UUID, row["service_queue_id"]),
        display_name=cast(str, row["display_name"]),
        iso_weekdays=tuple(int(day) for day in cast(list[int], row["iso_weekdays"])),
        starts_at=cast(time, row["starts_at"]),
        ends_at=cast(time | None, row["ends_at"]),
        turn_cap=cast(int | None, row["turn_cap"]),
        remote_opens_at=cast(time | None, row["remote_opens_at"]),
        active=bool(row["active"]),
        revision=int(row["revision"]),
    )


def session_to_json(item: QueueSession) -> dict[str, object]:
    return {
        "id": str(item.id),
        "service_queue_id": str(item.queue_id),
        "display_name": item.display_name,
        "iso_weekdays": list(item.iso_weekdays),
        "starts_at": item.starts_at.isoformat(),
        "ends_at": item.ends_at.isoformat() if item.ends_at else None,
        "turn_cap": item.turn_cap,
        "remote_opens_at": item.remote_opens_at.isoformat() if item.remote_opens_at else None,
        "active": item.active,
        "revision": item.revision,
    }


def session_from_json(value: dict[str, object]) -> QueueSession:
    ends = value.get("ends_at")
    remote = value.get("remote_opens_at")
    return QueueSession(
        id=UUID(cast(str, value["id"])),
        queue_id=UUID(cast(str, value["service_queue_id"])),
        display_name=cast(str, value["display_name"]),
        iso_weekdays=tuple(int(day) for day in cast(list[int], value["iso_weekdays"])),
        starts_at=time.fromisoformat(cast(str, value["starts_at"])),
        ends_at=time.fromisoformat(cast(str, ends)) if ends else None,
        turn_cap=cast(int | None, value.get("turn_cap")),
        remote_opens_at=time.fromisoformat(cast(str, remote)) if remote else None,
        active=bool(value["active"]),
        revision=int(cast(int, value["revision"])),
    )


async def load_sessions(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    *,
    include_inactive: bool = False,
    lock: bool = False,
) -> tuple[QueueSession, ...]:
    rows = (
        (
            await session.execute(
                text(
                    f"SELECT {SESSION_COLUMNS} FROM request_engine.queue_sessions "
                    "WHERE organization_id = :organization_id AND service_queue_id = :queue_id"
                    + ("" if include_inactive else " AND active")
                    + " ORDER BY starts_at, id"
                    + (" FOR UPDATE" if lock else "")
                ),
                {"organization_id": organization_id, "queue_id": queue_id},
            )
        )
        .mappings()
        .all()
    )
    return tuple(session_from_row(row) for row in rows)


@dataclass(frozen=True, slots=True)
class SessionDelay:
    delay_id: UUID
    queue_session_id: UUID | None
    service_date: date
    planned_start_at: datetime | None
    starts_at: datetime
    reason: str | None
    created_at: datetime


async def latest_delays(
    session: AsyncSession, organization_id: UUID, queue_id: UUID, service_date: date
) -> dict[UUID | None, SessionDelay]:
    """The latest reported start of each session of that day (None = the whole day)."""

    rows = (
        (
            await session.execute(
                text(
                    """
                    SELECT DISTINCT ON (queue_session_id)
                           id, queue_session_id, service_date, planned_start_at, starts_at,
                           reason, created_at
                      FROM request_engine.queue_session_delays
                     WHERE organization_id = :organization_id
                       AND service_queue_id = :queue_id AND service_date = :service_date
                     ORDER BY queue_session_id, created_at DESC, id DESC
                    """
                ),
                {
                    "organization_id": organization_id,
                    "queue_id": queue_id,
                    "service_date": service_date,
                },
            )
        )
        .mappings()
        .all()
    )
    return {
        cast(UUID | None, row["queue_session_id"]): SessionDelay(
            delay_id=cast(UUID, row["id"]),
            queue_session_id=cast(UUID | None, row["queue_session_id"]),
            service_date=cast(date, row["service_date"]),
            planned_start_at=cast(datetime | None, row["planned_start_at"]),
            starts_at=cast(datetime, row["starts_at"]),
            reason=cast(str | None, row["reason"]),
            created_at=cast(datetime, row["created_at"]),
        )
        for row in rows
    }
