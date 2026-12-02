"""The worker's queue-day stream (design ``fila`` Q0 B4 and Q2 notices).

Every minute: discover the queues with live turns (``request_cmd.find_queue_day_scopes``,
identities only, worker role), then for each queue in an ordinary tenant transaction
close its past service days (``day_close``) and hand the queue to ``on_scope`` (the
worker composition evaluates the turn notices that depend on time). A failure in one
queue never stops the others; the next tick retries it.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from sqlalchemy import text

from request_engine.modules.queue.adapters.db.day_close import close_past_service_days
from request_engine.modules.queue.adapters.db.turn_order import queue_service_day
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.worker.runtime import WorkerItemOutcome, WorkerItemState

LOGGER = logging.getLogger(__name__)
_DISCOVERY = text(
    "SELECT organization_id, service_queue_id FROM request_cmd.find_queue_day_scopes(:limit)"
)


@dataclass(frozen=True, slots=True)
class QueueDayConfig:
    interval: timedelta = timedelta(seconds=60)
    batch_limit: int = 500

    def __post_init__(self) -> None:
        if not timedelta(seconds=10) <= self.interval <= timedelta(minutes=15):
            raise ValueError("queue-day interval must be between 10 s and 15 min")
        if not 1 <= self.batch_limit <= 500:
            raise ValueError("queue-day batch_limit must be between 1 and 500")


QueueScopeCallback = Callable[[UUID, UUID], Awaitable[object]]


class QueueDayRuntime:
    def __init__(
        self,
        worker_session_factory: SessionFactory,
        domain_session_factory: SessionFactory,
        on_scope: QueueScopeCallback | None = None,
        config: QueueDayConfig | None = None,
    ) -> None:
        if worker_session_factory is domain_session_factory:
            raise ValueError("queue-day discovery and repair need distinct session factories")
        self._worker = worker_session_factory
        self._domain = domain_session_factory
        self._on_scope = on_scope
        self._config = config or QueueDayConfig()

    async def run_once(self) -> tuple[WorkerItemOutcome, ...]:
        async with self._worker() as session:
            scopes = (await session.execute(_DISCOVERY, {"limit": self._config.batch_limit})).all()
        outcomes: list[WorkerItemOutcome] = []
        for organization_id, queue_id in scopes:
            try:
                closed = await self._close(organization_id, queue_id)
                if self._on_scope is not None:
                    await self._on_scope(organization_id, queue_id)
            except Exception:  # one queue must not stop the others; next tick retries
                LOGGER.exception("queue_day_scope_failed queue=%s", queue_id)
                outcomes.append(
                    WorkerItemOutcome(queue_id, WorkerItemState.RETRY, "queue_day_failed")
                )
                continue
            if closed:
                outcomes.append(
                    WorkerItemOutcome(queue_id, WorkerItemState.COMPLETED, "queue_day_closed")
                )
        return tuple(outcomes)

    async def _close(self, organization_id: UUID, queue_id: UUID) -> int:
        async with tenant_transaction(self._domain, organization_id) as session:
            # Same serialization root as admissions and calls.
            await session.execute(
                text(
                    "SELECT 1 FROM request_engine.service_queues "
                    "WHERE organization_id = :organization_id AND id = :queue_id FOR UPDATE"
                ),
                {"organization_id": organization_id, "queue_id": queue_id},
            )
            today = await queue_service_day(session, organization_id, queue_id)
            return await close_past_service_days(session, organization_id, queue_id, today)

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            await self.run_once()
            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=self._config.interval.total_seconds()
                )
            except TimeoutError:
                continue
