"""When a turn's consultation starts: planned (session or clinic) and reported (ADR 0030, F6).

The planned start of a turn's day is its session's start (``queue_sessions.starts_at``),
else the queue location's first opening that day. A reported delay
(``queue_session_delays``, latest wins; a fact of the session wins over a whole-day fact,
and a whole-day fact moves only a start before it) replaces it: «la doctora empieza a
las 10:00». The estimator, the ticket, the availability read and the notices read the
start from here, so they never disagree.
Read-only.
"""

from dataclasses import dataclass
from datetime import date, datetime, time
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.queue_session_store import (
    SessionDelay,
    latest_delays,
    load_sessions,
)
from request_engine.modules.queue.adapters.db.turn_admission import day_hours
from request_engine.modules.queue.domain.turn_sessions import QueueSession


@dataclass(frozen=True, slots=True)
class TurnDayStart:
    session: QueueSession | None
    planned_start_at: datetime | None
    delay: SessionDelay | None

    @property
    def reported_start_at(self) -> datetime | None:
        return self.delay.starts_at if self.delay is not None else None

    @property
    def start_at(self) -> datetime | None:
        return self.reported_start_at or self.planned_start_at

    @property
    def delayed(self) -> bool:
        reported = self.reported_start_at
        return reported is not None and (
            self.planned_start_at is None or reported > self.planned_start_at
        )


class TurnDayStarts:
    """Per-read cache of ``turn_day_start`` by (day, session)."""

    def __init__(
        self, session: AsyncSession, organization_id: UUID, queue_id: UUID, timezone: str
    ) -> None:
        self._session = session
        self._organization_id = organization_id
        self._queue_id = queue_id
        self._timezone = timezone
        self._known: dict[tuple[date, UUID | None], TurnDayStart] = {}

    async def get(self, service_date: date, queue_session_id: UUID | None) -> TurnDayStart:
        key = (service_date, queue_session_id)
        if key not in self._known:
            self._known[key] = await turn_day_start(
                self._session,
                organization_id=self._organization_id,
                queue_id=self._queue_id,
                service_date=service_date,
                queue_session_id=queue_session_id,
                timezone=self._timezone,
            )
        return self._known[key]


async def queue_timezone(session: AsyncSession, organization_id: UUID, queue_id: UUID) -> str:
    return str(
        (
            await session.execute(
                text("SELECT request_engine.service_queue_timezone(:organization_id, :queue_id)"),
                {"organization_id": organization_id, "queue_id": queue_id},
            )
        ).scalar_one()
    )


def local_instant(service_date: date, local: time, timezone: str) -> datetime:
    return datetime.combine(service_date, local, tzinfo=ZoneInfo(timezone))


async def turn_day_start(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    service_date: date,
    queue_session_id: UUID | None,
    timezone: str | None = None,
) -> TurnDayStart:
    zone = timezone or await queue_timezone(session, organization_id, queue_id)
    chosen: QueueSession | None = None
    if queue_session_id is not None:
        sessions = await load_sessions(session, organization_id, queue_id, include_inactive=True)
        chosen = next((item for item in sessions if item.id == queue_session_id), None)
    if chosen is not None:
        planned: datetime | None = local_instant(service_date, chosen.starts_at, zone)
    else:
        opens = (await day_hours(session, organization_id, queue_id, service_date)).opens
        planned = local_instant(service_date, opens, zone) if opens is not None else None
    delays = await latest_delays(session, organization_id, queue_id, service_date)
    delay = delays.get(queue_session_id) if queue_session_id is not None else None
    whole_day = delays.get(None)
    if (
        delay is None
        and whole_day is not None
        and (planned is None or whole_day.starts_at > planned)
    ):
        # A whole-day fact («today she starts at 10») moves only what starts before it.
        delay = whole_day
    return TurnDayStart(session=chosen, planned_start_at=planned, delay=delay)
