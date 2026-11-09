from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.contracts.lifecycle import ReservationLifecycleSnapshot
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.scheduling.store import schedule_action

NO_SHOW_ACTION_TYPE = "evaluate_no_show"
NO_SHOW_ACTION_VERSION = 1


class PostgresReservationLifecycleScheduling:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def reconcile_reservation_schedule(
        self,
        snapshot: ReservationLifecycleSnapshot,
        *,
        source_event_id: UUID,
    ) -> None:
        del source_event_id
        async with tenant_transaction(self._session_factory, snapshot.organization_id) as session:
            if snapshot.status != "confirmed" or snapshot.no_show_after_minutes is None:
                await _cancel_pending(
                    session,
                    snapshot.organization_id,
                    snapshot.reservation_id,
                    keep_dedupe_key=None,
                )
                return
            dedupe_key = (
                f"booking:no-show:{snapshot.reservation_id}:{snapshot.start_at.isoformat()}:v1"
            )
            await _cancel_pending(
                session,
                snapshot.organization_id,
                snapshot.reservation_id,
                keep_dedupe_key=dedupe_key,
            )
            execute_at = await _no_show_execute_at(
                session,
                snapshot.organization_id,
                dedupe_key,
                snapshot.start_at + timedelta(minutes=snapshot.no_show_after_minutes),
            )
            await schedule_action(
                session,
                organization_id=snapshot.organization_id,
                owner_module="booking",
                action_type=NO_SHOW_ACTION_TYPE,
                action_version=NO_SHOW_ACTION_VERSION,
                subject_kind="Reservation",
                subject_id=snapshot.reservation_id,
                dedupe_key=dedupe_key,
                execute_at=execute_at,
                payload={
                    "reservation_id": str(snapshot.reservation_id),
                    "lifecycle_key": snapshot.start_at.isoformat(),
                },
                max_attempts=8,
            )

    async def cancel_reservation_schedule(
        self,
        organization_id: UUID,
        reservation_id: UUID,
    ) -> None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            await _cancel_pending(
                session,
                organization_id,
                reservation_id,
                keep_dedupe_key=None,
            )


async def _no_show_execute_at(
    session: AsyncSession,
    organization_id: UUID,
    dedupe_key: str,
    moment: datetime,
) -> datetime:
    """The no-show instant for one (Reservation, start) generation.

    ``moment`` is start + no_show_after_minutes from the Reservation's frozen policy
    snapshot. When it has already passed, the action is due now (clamped to the DB
    clock), but only the FIRST scheduling clamps: once the generation's dedupe key has
    a row (pending, leased, completed, dead or cancelled), a retried or replayed
    lifecycle fact reuses that row's recorded instant instead of clamping again, so
    the replay is the same scheduled work and never moves, duplicates or revives it.
    A recorded instant earlier than ``moment`` is not a clamp of this generation and
    still conflicts in ``schedule_action``.
    """

    db_now = cast(
        datetime,
        (await session.execute(text("SELECT clock_timestamp()"))).scalar_one(),
    )
    if moment > db_now:
        return moment
    recorded = cast(
        datetime | None,
        (
            await session.execute(
                text(
                    """
                    SELECT execute_at
                    FROM request_engine.scheduled_actions
                    WHERE organization_id = :organization_id
                      AND dedupe_key = :dedupe_key
                    """
                ),
                {"organization_id": organization_id, "dedupe_key": dedupe_key},
            )
        ).scalar_one_or_none(),
    )
    if recorded is not None and recorded >= moment:
        return recorded
    return db_now


async def _cancel_pending(
    session: AsyncSession,
    organization_id: UUID,
    reservation_id: UUID,
    *,
    keep_dedupe_key: str | None,
) -> None:
    await session.execute(
        text(
            """
            UPDATE request_engine.scheduled_actions
            SET status = 'cancelled', updated_at = clock_timestamp()
            WHERE organization_id = :organization_id
              AND owner_module = 'booking'
              AND action_type = :action_type
              AND subject_kind = 'Reservation'
              AND subject_id = :reservation_id
              AND status = 'pending'
              AND (
                  CAST(:keep_dedupe_key AS text) IS NULL
                  OR dedupe_key <> CAST(:keep_dedupe_key AS text)
              )
            """
        ),
        {
            "organization_id": organization_id,
            "reservation_id": reservation_id,
            "action_type": NO_SHOW_ACTION_TYPE,
            "keep_dedupe_key": keep_dedupe_key,
        },
    )
