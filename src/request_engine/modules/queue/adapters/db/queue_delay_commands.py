"""``queue.report_delay``: «la doctora empieza a las 10:00» (ADR 0030, F6).

One tenant transaction: lock the service queue row (the root every admission and call
locks) -> validate the day (today .. today + 60) and the session (it runs that day) ->
append the immutable ``queue_session_delays`` fact (latest wins) -> audit -> outbox
``queue.session_delayed.v1`` (PII-free; the turn-notice handler re-evaluates the queue
and tells each waiting turn of that day and session once per fact) -> idempotency.

The fact changes no turn: numbers and order stay. The estimator, the ticket and the
availability read use the reported start (``turn_day_start``). The free-text reason is
for staff reads only; it never goes into a patient notice.
"""

from datetime import date, datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.live_queue_locking import lock_active_queue
from request_engine.modules.queue.adapters.db.queue_session_store import load_sessions
from request_engine.modules.queue.adapters.db.turn_day_start import (
    local_instant,
    queue_timezone,
    turn_day_start,
)
from request_engine.modules.queue.adapters.db.turn_order import queue_service_day
from request_engine.modules.queue.application.commands.configure_sessions import (
    ReportDelayCommand,
    ReportedDelay,
)
from request_engine.modules.queue.application.turn_day_errors import (
    QueueDelayInvalid,
    QueueSessionNotFound,
)
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.outbox.postgres import append_outbox

_CAPABILITY = "queue.report_delay"
DELAY_HORIZON_DAYS = 60


def _delay_json(delay: ReportedDelay) -> dict[str, object]:
    return {
        "delay_id": str(delay.delay_id),
        "queue_id": str(delay.queue_id),
        "queue_session_id": str(delay.queue_session_id) if delay.queue_session_id else None,
        "service_date": delay.service_date.isoformat(),
        "planned_start_at": delay.planned_start_at.isoformat() if delay.planned_start_at else None,
        "starts_at": delay.starts_at.isoformat(),
        "reason": delay.reason,
        "affected_turns": delay.affected_turns,
        "created_at": delay.created_at.isoformat(),
    }


def _delay_from_json(value: dict[str, object]) -> ReportedDelay:
    session_id = value.get("queue_session_id")
    planned = value.get("planned_start_at")
    return ReportedDelay(
        delay_id=UUID(cast(str, value["delay_id"])),
        queue_id=UUID(cast(str, value["queue_id"])),
        queue_session_id=UUID(cast(str, session_id)) if session_id else None,
        service_date=date.fromisoformat(cast(str, value["service_date"])),
        planned_start_at=datetime.fromisoformat(cast(str, planned)) if planned else None,
        starts_at=datetime.fromisoformat(cast(str, value["starts_at"])),
        reason=cast(str | None, value.get("reason")),
        affected_turns=int(cast(int, value["affected_turns"])),
        created_at=datetime.fromisoformat(cast(str, value["created_at"])),
    )


async def _affected_turns(session: AsyncSession, command: ReportDelayCommand) -> int:
    return int(
        (
            await session.execute(
                text(
                    """
                    SELECT count(*) FROM request_engine.queue_entries
                     WHERE organization_id = :organization_id AND service_queue_id = :queue_id
                       AND service_date = :service_date AND status = 'waiting'
                       AND (CAST(:session_id AS uuid) IS NULL OR queue_session_id = :session_id)
                    """
                ),
                {
                    "organization_id": command.organization_id,
                    "queue_id": command.queue_id,
                    "service_date": command.service_date,
                    "session_id": command.queue_session_id,
                },
            )
        ).scalar_one()
    )


class PostgresQueueDelayCommands:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def report_delay(self, command: ReportDelayCommand) -> ReportedDelay:
        if command.reason is not None and (
            command.reason != command.reason.strip() or not 1 <= len(command.reason) <= 120
        ):
            raise QueueDelayInvalid("reason_invalid")
        fingerprint = command_fingerprint(
            _CAPABILITY,
            {
                "queue_id": command.queue_id,
                "service_date": command.service_date,
                "queue_session_id": command.queue_session_id,
                "starts_at_local": command.starts_at_local.isoformat(),
                "reason": command.reason,
            },
        )
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability=_CAPABILITY,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return _delay_from_json(cast(dict[str, object], replay["delay"]))
            await lock_active_queue(session, command.organization_id, command.queue_id)
            today = await queue_service_day(session, command.organization_id, command.queue_id)
            if command.service_date < today:
                raise QueueDelayInvalid("past_day")
            if command.service_date > today + timedelta(days=DELAY_HORIZON_DAYS):
                raise QueueDelayInvalid("beyond_horizon")
            if command.queue_session_id is not None:
                sessions = await load_sessions(session, command.organization_id, command.queue_id)
                known = next(
                    (item for item in sessions if item.id == command.queue_session_id), None
                )
                if known is None:
                    raise QueueSessionNotFound(command.queue_id, command.queue_session_id)
                if not known.runs_on(command.service_date):
                    raise QueueDelayInvalid("session_not_on_day")
            timezone = await queue_timezone(session, command.organization_id, command.queue_id)
            planned = (
                await turn_day_start(
                    session,
                    organization_id=command.organization_id,
                    queue_id=command.queue_id,
                    service_date=command.service_date,
                    queue_session_id=command.queue_session_id,
                    timezone=timezone,
                )
            ).planned_start_at
            starts_at = local_instant(command.service_date, command.starts_at_local, timezone)
            row = (
                await session.execute(
                    text(
                        """
                        INSERT INTO request_engine.queue_session_delays (
                            organization_id, service_queue_id, queue_session_id, service_date,
                            planned_start_at, starts_at, reason, created_by_principal_id
                        ) VALUES (
                            :organization_id, :queue_id, :session_id, :service_date,
                            :planned, :starts_at, :reason, :principal_id
                        ) RETURNING id, created_at
                        """
                    ),
                    {
                        "organization_id": command.organization_id,
                        "queue_id": command.queue_id,
                        "session_id": command.queue_session_id,
                        "service_date": command.service_date,
                        "planned": planned,
                        "starts_at": starts_at,
                        "reason": command.reason,
                        "principal_id": command.principal_id,
                    },
                )
            ).one()
            delay = ReportedDelay(
                delay_id=cast(UUID, row[0]),
                queue_id=command.queue_id,
                queue_session_id=command.queue_session_id,
                service_date=command.service_date,
                planned_start_at=planned,
                starts_at=starts_at,
                reason=command.reason,
                affected_turns=await _affected_turns(session, command),
                created_at=cast(datetime, row[1]),
            )
            payload = _delay_json(delay)
            await append_audit(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                command_name=_CAPABILITY,
                aggregate_kind="ServiceQueue",
                aggregate_id=command.queue_id,
                idempotency_id=idempotency_id,
                details=payload,
            )
            await append_outbox(
                session,
                organization_id=command.organization_id,
                event_type="queue.session_delayed.v1",
                aggregate_kind="ServiceQueue",
                aggregate_id=command.queue_id,
                payload={
                    "queue_id": str(command.queue_id),
                    "queue_session_id": payload["queue_session_id"],
                    "service_date": payload["service_date"],
                    "delay_id": payload["delay_id"],
                    "starts_at": payload["starts_at"],
                },
            )
            await complete_idempotency(session, idempotency_id, {"delay": payload})
            return delay
