"""Desk order commands (F7g): manual placement, priority kind and return to waiting.

READ/PLAN/LOCK/VALIDATE/WRITE/EMIT, shared with ``call_next`` and the F7e triage
commands: resolve the entry's queue -> lock the service queue row -> close past days ->
lock the entry (revision fence, must be ``waiting``) -> validate the anchor (FOR SHARE,
same queue, today, ``waiting``, not itself) -> append the fact -> bump the entry
revision -> audit + outbox -> idempotency. Every order fact is written under the queue
lock, so ``call_next`` (same lock) sees either all of a command or none of it.
"""

from dataclasses import replace
from datetime import date, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.day_close import close_past_service_days
from request_engine.modules.queue.adapters.db.live_queue_locking import lock_active_queue
from request_engine.modules.queue.adapters.db.triage_audit import (
    append_triage_audit,
    append_triage_event,
)
from request_engine.modules.queue.adapters.db.triage_entry import (
    bump_waiting_revision,
    lock_waiting_entry,
    queue_id_for_entry,
)
from request_engine.modules.queue.adapters.db.turn_order import load_turn_order, queue_service_day
from request_engine.modules.queue.adapters.db.turn_policy_store import load_turn_policy
from request_engine.modules.queue.application.commands.queue_order import (
    PlaceTurnCommand,
    ReturnToWaitingCommand,
    SetTurnPriorityCommand,
)
from request_engine.modules.queue.application.errors import QueueEntryRevisionConflict
from request_engine.modules.queue.application.triage_errors import (
    QueueAnchorInvalid,
    QueueEntryNotCalled,
)
from request_engine.modules.queue.contracts.queue_order import (
    RETURN_PLACEMENTS,
    QueueOrderResult,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)


class PostgresQueueOrderCommands:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def place(self, command: PlaceTurnCommand) -> QueueOrderResult:
        fingerprint = command_fingerprint(
            "queue.place",
            {
                "queue_entry_id": command.queue_entry_id,
                "before_queue_entry_id": command.before_queue_entry_id,
                "expected_revision": command.expected_revision,
                "reason": command.reason,
            },
        )
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idem_id, replay = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability="queue.place",
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return order_result_from_json(cast(dict[str, object], replay["result"]))
            queue_id, today = await _lock_waiting_turn(
                session,
                command.organization_id,
                command.queue_entry_id,
                command.expected_revision,
            )
            anchor = command.before_queue_entry_id
            if anchor is not None:
                await _require_anchor(
                    session,
                    command.organization_id,
                    queue_id,
                    today,
                    command.queue_entry_id,
                    anchor,
                )
            recorded_at = await insert_placement_fact(
                session,
                organization_id=command.organization_id,
                entry_id=command.queue_entry_id,
                anchor=anchor,
                principal_id=command.principal_id,
                reason=command.reason,
            )
            revision = await bump_waiting_revision(
                session, command.organization_id, command.queue_entry_id
            )
            result = await _result(
                session,
                organization_id=command.organization_id,
                queue_id=queue_id,
                today=today,
                entry_id=command.queue_entry_id,
                revision=revision,
                action="place",
                before=anchor,
                reason=command.reason,
                recorded_at=recorded_at,
            )
            details: dict[str, object] = {
                "queue_id": str(queue_id),
                "before_queue_entry_id": str(anchor) if anchor is not None else None,
                "position": result.position,
            }
            await append_triage_audit(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                command_name="queue.place",
                entry_id=command.queue_entry_id,
                details=details,
                idempotency_id=idem_id,
            )
            await append_triage_event(
                session,
                organization_id=command.organization_id,
                entry_id=command.queue_entry_id,
                event_type="queue.entry_placed.v1",
                payload={**details, "revision": revision},
            )
            await complete_idempotency(session, idem_id, {"result": order_result_to_json(result)})
            return result

    async def set_priority(self, command: SetTurnPriorityCommand) -> QueueOrderResult:
        fingerprint = command_fingerprint(
            "queue.set_priority",
            {
                "queue_entry_id": command.queue_entry_id,
                "priority": command.priority.value,
                "expected_revision": command.expected_revision,
                "reason": command.reason,
            },
        )
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idem_id, replay = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability="queue.set_priority",
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return order_result_from_json(cast(dict[str, object], replay["result"]))
            queue_id, today = await _lock_waiting_turn(
                session,
                command.organization_id,
                command.queue_entry_id,
                command.expected_revision,
            )
            recorded_at = await insert_priority_fact(
                session,
                organization_id=command.organization_id,
                entry_id=command.queue_entry_id,
                principal_id=command.principal_id,
                priority=command.priority.value,
                reason=command.reason,
            )
            revision = await bump_waiting_revision(
                session, command.organization_id, command.queue_entry_id
            )
            result = await _result(
                session,
                organization_id=command.organization_id,
                queue_id=queue_id,
                today=today,
                entry_id=command.queue_entry_id,
                revision=revision,
                action="set_priority",
                before=None,
                reason=command.reason,
                recorded_at=recorded_at,
            )
            details: dict[str, object] = {
                "queue_id": str(queue_id),
                "priority": command.priority.value,
                "position": result.position,
            }
            await append_triage_audit(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                command_name="queue.set_priority",
                entry_id=command.queue_entry_id,
                details=details,
                idempotency_id=idem_id,
            )
            await append_triage_event(
                session,
                organization_id=command.organization_id,
                entry_id=command.queue_entry_id,
                event_type="queue.entry_priority_set.v1",
                payload={**details, "revision": revision},
            )
            await complete_idempotency(session, idem_id, {"result": order_result_to_json(result)})
            return result

    async def return_to_waiting(self, command: ReturnToWaitingCommand) -> QueueOrderResult:
        if command.placement not in RETURN_PLACEMENTS:
            raise ValueError(f"unknown return placement {command.placement!r}")
        fingerprint = command_fingerprint(
            "queue.return_to_waiting",
            {
                "queue_entry_id": command.queue_entry_id,
                "placement": command.placement,
                "expected_revision": command.expected_revision,
                "reason": command.reason,
            },
        )
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idem_id, replay = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability="queue.return_to_waiting",
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return order_result_from_json(cast(dict[str, object], replay["result"]))
            org, entry_id = command.organization_id, command.queue_entry_id
            queue_id = await queue_id_for_entry(session, org, entry_id)
            await lock_active_queue(session, org, queue_id)
            today = await queue_service_day(session, org, queue_id)
            # A past day's called turn is closed (cancelled) here and cannot come back.
            await close_past_service_days(session, org, queue_id, today)
            called_at = await _lock_called_entry(session, org, entry_id, command.expected_revision)
            anchor: UUID | None = None
            if command.placement == "next":
                # Today's head before this turn rejoins (it is not waiting yet).
                policy = (await load_turn_policy(session, org, queue_id)).policy
                order = await load_turn_order(
                    session,
                    organization_id=org,
                    queue_id=queue_id,
                    service_date=today,
                    policy=policy,
                )
                anchor = order[0].entry_id if order else None
            # The fact first: the transition guard admits called -> waiting only for a
            # call retracted by a return fact.
            recorded_at = cast(
                datetime,
                (
                    await session.execute(
                        text(
                            """
                            INSERT INTO request_engine.queue_entry_returns (
                                organization_id, queue_entry_id, placement, called_at,
                                created_by_principal_id, reason
                            ) VALUES (
                                :organization_id, :entry_id, :placement, :called_at,
                                :principal_id, :reason
                            ) RETURNING created_at
                            """
                        ),
                        {
                            "organization_id": org,
                            "entry_id": entry_id,
                            "placement": command.placement,
                            "called_at": called_at,
                            "principal_id": command.principal_id,
                            "reason": command.reason,
                        },
                    )
                ).scalar_one(),
            )
            returned = (
                await session.execute(
                    text(
                        """
                        UPDATE request_engine.queue_entries
                           SET status = 'waiting', called_at = NULL, revision = revision + 1
                         WHERE organization_id = :organization_id AND id = :entry_id
                           AND status = 'called'
                        RETURNING revision, ticket_number
                        """
                    ),
                    {"organization_id": org, "entry_id": entry_id},
                )
            ).one()
            if command.placement == "end" or anchor is not None:
                await insert_placement_fact(
                    session,
                    organization_id=org,
                    entry_id=entry_id,
                    anchor=anchor,
                    principal_id=command.principal_id,
                    reason=command.reason,
                )
            revision = int(returned[0])
            result = replace(
                await _result(
                    session,
                    organization_id=org,
                    queue_id=queue_id,
                    today=today,
                    entry_id=entry_id,
                    revision=revision,
                    action="return_to_waiting",
                    before=anchor,
                    reason=command.reason,
                    recorded_at=recorded_at,
                ),
                placement=command.placement,
            )
            details: dict[str, object] = {
                "queue_id": str(queue_id),
                "placement": command.placement,
                "position": result.position,
                "ticket_number": returned[1],
                "retracted_called_at": called_at.isoformat(),
            }
            await append_triage_audit(
                session,
                organization_id=org,
                principal_id=command.principal_id,
                command_name="queue.return_to_waiting",
                entry_id=entry_id,
                details=details,
                idempotency_id=idem_id,
            )
            await append_triage_event(
                session,
                organization_id=org,
                entry_id=entry_id,
                event_type="queue.entry_returned.v1",
                payload={**details, "revision": revision},
            )
            await complete_idempotency(session, idem_id, {"result": order_result_to_json(result)})
            return result


async def _lock_called_entry(
    session: AsyncSession, organization_id: UUID, entry_id: UUID, expected_revision: int
) -> datetime:
    row = (
        await session.execute(
            text(
                "SELECT status, revision, called_at FROM request_engine.queue_entries "
                "WHERE organization_id = :organization_id AND id = :entry_id FOR UPDATE"
            ),
            {"organization_id": organization_id, "entry_id": entry_id},
        )
    ).one()
    if int(row[1]) != expected_revision:
        raise QueueEntryRevisionConflict(entry_id, expected_revision, int(row[1]))
    if row[0] != "called" or row[2] is None:
        raise QueueEntryNotCalled(entry_id, cast(str, row[0]))
    return cast(datetime, row[2])


async def insert_placement_fact(
    session: AsyncSession,
    *,
    organization_id: UUID,
    entry_id: UUID,
    anchor: UUID | None,
    principal_id: UUID,
    reason: str | None,
) -> datetime:
    return cast(
        datetime,
        (
            await session.execute(
                text(
                    """
                    INSERT INTO request_engine.queue_entry_placements (
                        organization_id, queue_entry_id, before_queue_entry_id,
                        created_by_principal_id, reason
                    ) VALUES (
                        :organization_id, :entry_id, :anchor, :principal_id, :reason
                    ) RETURNING created_at
                    """
                ),
                {
                    "organization_id": organization_id,
                    "entry_id": entry_id,
                    "anchor": anchor,
                    "principal_id": principal_id,
                    "reason": reason,
                },
            )
        ).scalar_one(),
    )


async def insert_priority_fact(
    session: AsyncSession,
    *,
    organization_id: UUID,
    entry_id: UUID,
    principal_id: UUID,
    priority: str,
    reason: str | None,
) -> datetime:
    """Append a priority fact (also used by a desk admission that carries a priority)."""

    return cast(
        datetime,
        (
            await session.execute(
                text(
                    """
                    INSERT INTO request_engine.queue_entry_priorities (
                        organization_id, queue_entry_id, priority, created_by_principal_id,
                        reason
                    ) VALUES (
                        :organization_id, :entry_id, :priority, :principal_id, :reason
                    ) RETURNING created_at
                    """
                ),
                {
                    "organization_id": organization_id,
                    "entry_id": entry_id,
                    "priority": priority,
                    "principal_id": principal_id,
                    "reason": reason,
                },
            )
        ).scalar_one(),
    )


async def _lock_waiting_turn(
    session: AsyncSession, organization_id: UUID, entry_id: UUID, expected_revision: int
) -> tuple[UUID, date]:
    queue_id = await queue_id_for_entry(session, organization_id, entry_id)
    await lock_active_queue(session, organization_id, queue_id)
    today = await queue_service_day(session, organization_id, queue_id)
    await close_past_service_days(session, organization_id, queue_id, today)
    await lock_waiting_entry(session, organization_id, queue_id, entry_id, expected_revision)
    return queue_id, today


async def _require_anchor(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    today: date,
    entry_id: UUID,
    anchor_id: UUID,
) -> None:
    if anchor_id == entry_id:
        raise QueueAnchorInvalid(entry_id, anchor_id, "self")
    row = (
        await session.execute(
            text(
                "SELECT service_queue_id, service_date, status "
                "FROM request_engine.queue_entries "
                "WHERE organization_id = :organization_id AND id = :anchor_id FOR SHARE"
            ),
            {"organization_id": organization_id, "anchor_id": anchor_id},
        )
    ).first()
    if row is None:
        raise QueueAnchorInvalid(entry_id, anchor_id, "not_found")
    if row[0] != queue_id:
        raise QueueAnchorInvalid(entry_id, anchor_id, "other_queue")
    if row[1] != today:
        raise QueueAnchorInvalid(entry_id, anchor_id, "other_day")
    if row[2] != "waiting":
        raise QueueAnchorInvalid(entry_id, anchor_id, "not_waiting")


async def _result(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    today: date,
    entry_id: UUID,
    revision: int,
    action: str,
    before: UUID | None,
    reason: str | None,
    recorded_at: datetime,
) -> QueueOrderResult:
    policy = (await load_turn_policy(session, organization_id, queue_id)).policy
    order = await load_turn_order(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        service_date=today,
        policy=policy,
    )
    position = next((turn.position for turn in order if turn.entry_id == entry_id), None)
    latest = (
        await session.execute(
            text(
                "SELECT priority, reason FROM request_engine.queue_entry_priorities "
                "WHERE organization_id = :organization_id AND queue_entry_id = :entry_id "
                "ORDER BY created_at DESC, id DESC LIMIT 1"
            ),
            {"organization_id": organization_id, "entry_id": entry_id},
        )
    ).first()
    return QueueOrderResult(
        queue_entry_id=entry_id,
        queue_id=queue_id,
        status="waiting",
        revision=revision,
        action=action,
        priority=cast(str, latest[0]) if latest is not None else "none",
        priority_reason=cast(str | None, latest[1]) if latest is not None else None,
        position=position,
        before_queue_entry_id=before,
        reason=reason,
        recorded_at=recorded_at,
    )


def order_result_to_json(result: QueueOrderResult) -> dict[str, object]:
    return {
        "queue_entry_id": str(result.queue_entry_id),
        "queue_id": str(result.queue_id),
        "status": result.status,
        "revision": result.revision,
        "action": result.action,
        "priority": result.priority,
        "priority_reason": result.priority_reason,
        "position": result.position,
        "before_queue_entry_id": (
            str(result.before_queue_entry_id) if result.before_queue_entry_id else None
        ),
        "reason": result.reason,
        "recorded_at": result.recorded_at.isoformat(),
        "placement": result.placement,
    }


def order_result_from_json(data: dict[str, object]) -> QueueOrderResult:
    before = cast(str | None, data["before_queue_entry_id"])
    return QueueOrderResult(
        queue_entry_id=UUID(cast(str, data["queue_entry_id"])),
        queue_id=UUID(cast(str, data["queue_id"])),
        status=cast(str, data["status"]),
        revision=cast(int, data["revision"]),
        action=cast(str, data["action"]),
        priority=cast(str, data["priority"]),
        priority_reason=cast(str | None, data["priority_reason"]),
        position=cast(int | None, data["position"]),
        before_queue_entry_id=UUID(before) if before else None,
        reason=cast(str | None, data["reason"]),
        recorded_at=datetime.fromisoformat(cast(str, data["recorded_at"])),
        placement=cast(str | None, data.get("placement")),
    )
