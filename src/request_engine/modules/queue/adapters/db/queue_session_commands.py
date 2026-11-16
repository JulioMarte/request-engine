"""``queue.configure_sessions``: create, change and remove a queue's sessions (ADR 0030).

One tenant transaction per command: lock the service queue row (the root every
admission locks first) -> lock the queue's sessions -> validate (shape, overlap on a
shared weekday, unique active name, active turns not orphaned) -> write -> audit ->
outbox ``queue.session_configured.v1`` -> idempotency receipt.

Nothing is lost silently: removing a session, or a weekday of it, while it still has
active turns (today or later) is refused with ``queue_session_has_active_turns``; the
desk first moves or releases those turns. Changing the start time keeps every turn and
its number (the estimator uses the new time).
"""

from datetime import date
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.queue_session_store import (
    SESSION_COLUMNS,
    load_sessions,
    session_from_json,
    session_from_row,
    session_to_json,
)
from request_engine.modules.queue.adapters.db.service_queue_commands import lock_active_queue
from request_engine.modules.queue.adapters.db.turn_order import queue_service_day
from request_engine.modules.queue.application.commands.configure_sessions import (
    CreateSessionCommand,
    RemoveSessionCommand,
    SessionDefinition,
    UpdateSessionCommand,
)
from request_engine.modules.queue.application.turn_day_errors import (
    QueueSessionHasFutureTurns,
    QueueSessionInvalid,
    QueueSessionNameTaken,
    QueueSessionNotFound,
    QueueSessionOverlap,
    QueueSessionRevisionConflict,
)
from request_engine.modules.queue.domain.turn_sessions import (
    QueueSession,
    SessionShapeInvalid,
    overlapping_session,
    validate_session_shape,
)
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.outbox.postgres import append_outbox

_CAPABILITY = "queue.configure_sessions"


def _definition_json(definition: SessionDefinition) -> dict[str, object]:
    return {
        "display_name": definition.display_name,
        "iso_weekdays": sorted(definition.iso_weekdays),
        "starts_at": definition.starts_at.isoformat(),
        "ends_at": definition.ends_at.isoformat() if definition.ends_at else None,
        "turn_cap": definition.turn_cap,
        "remote_opens_at": (
            definition.remote_opens_at.isoformat() if definition.remote_opens_at else None
        ),
    }


def _validated(definition: SessionDefinition, others: tuple[QueueSession, ...]) -> tuple[int, ...]:
    try:
        weekdays = validate_session_shape(
            display_name=definition.display_name,
            iso_weekdays=definition.iso_weekdays,
            starts_at=definition.starts_at,
            ends_at=definition.ends_at,
            turn_cap=definition.turn_cap,
            remote_opens_at=definition.remote_opens_at,
        )
    except SessionShapeInvalid as exc:
        raise QueueSessionInvalid(exc.reason) from None
    for other in others:
        if other.display_name.lower() == definition.display_name.lower():
            raise QueueSessionNameTaken(definition.display_name)
    clash = overlapping_session(
        iso_weekdays=weekdays,
        starts_at=definition.starts_at,
        ends_at=definition.ends_at,
        others=others,
    )
    if clash is not None:
        raise QueueSessionOverlap(clash.id, clash.display_name)
    return weekdays


async def _active_turns(
    session: AsyncSession,
    organization_id: UUID,
    queue_id: UUID,
    session_id: UUID,
    today: date,
    weekdays: tuple[int, ...] | None,
) -> tuple[int, date | None]:
    """Active turns of the session from today on (only on ``weekdays`` when given)."""

    row = (
        await session.execute(
            text(
                """
                SELECT count(*), min(service_date)
                  FROM request_engine.queue_entries
                 WHERE organization_id = :organization_id AND service_queue_id = :queue_id
                   AND queue_session_id = :session_id AND service_date >= :today
                   AND status IN ('waiting', 'called', 'serving')
                   AND (CAST(:weekdays AS int[]) IS NULL
                        OR extract(isodow FROM service_date)::int = ANY(:weekdays))
                """
            ),
            {
                "organization_id": organization_id,
                "queue_id": queue_id,
                "session_id": session_id,
                "today": today,
                "weekdays": list(weekdays) if weekdays is not None else None,
            },
        )
    ).one()
    return int(row[0]), cast(date | None, row[1])


class PostgresQueueSessionCommands:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def list_sessions(
        self, organization_id: UUID, queue_id: UUID, *, include_inactive: bool
    ) -> tuple[QueueSession, ...]:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            await lock_active_queue(session, organization_id, queue_id, for_update=False)
            return await load_sessions(
                session, organization_id, queue_id, include_inactive=include_inactive
            )

    async def create_session(self, command: CreateSessionCommand) -> QueueSession:
        fingerprint = command_fingerprint(
            _CAPABILITY,
            {
                "action": "create",
                "queue_id": command.queue_id,
                **_definition_json(command.definition),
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
                return session_from_json(cast(dict[str, object], replay["session"]))
            await lock_active_queue(session, command.organization_id, command.queue_id)
            others = await load_sessions(
                session, command.organization_id, command.queue_id, lock=True
            )
            weekdays = _validated(command.definition, others)
            definition = command.definition
            row = (
                (
                    await session.execute(
                        text(
                            f"""
                            INSERT INTO request_engine.queue_sessions (
                                organization_id, service_queue_id, display_name, iso_weekdays,
                                starts_at, ends_at, turn_cap, remote_opens_at,
                                created_by_principal_id, updated_by_principal_id
                            ) VALUES (
                                :organization_id, :queue_id, :display_name, :weekdays,
                                :starts_at, :ends_at, :turn_cap, :remote_opens_at,
                                :principal_id, :principal_id
                            ) RETURNING {SESSION_COLUMNS}
                            """
                        ),
                        {
                            "organization_id": command.organization_id,
                            "queue_id": command.queue_id,
                            "display_name": definition.display_name,
                            "weekdays": list(weekdays),
                            "starts_at": definition.starts_at,
                            "ends_at": definition.ends_at,
                            "turn_cap": definition.turn_cap,
                            "remote_opens_at": definition.remote_opens_at,
                            "principal_id": command.principal_id,
                        },
                    )
                )
                .mappings()
                .one()
            )
            created = session_from_row(row)
            await _record(
                session,
                command.organization_id,
                command.principal_id,
                idempotency_id,
                created,
                "create",
            )
            return created

    async def update_session(self, command: UpdateSessionCommand) -> QueueSession:
        fingerprint = command_fingerprint(
            _CAPABILITY,
            {
                "action": "update",
                "queue_id": command.queue_id,
                "session_id": command.session_id,
                "expected_revision": command.expected_revision,
                **_definition_json(command.definition),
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
                return session_from_json(cast(dict[str, object], replay["session"]))
            await lock_active_queue(session, command.organization_id, command.queue_id)
            sessions = await load_sessions(
                session, command.organization_id, command.queue_id, lock=True
            )
            current = _require(sessions, command.queue_id, command.session_id)
            if current.revision != command.expected_revision:
                raise QueueSessionRevisionConflict(
                    command.session_id, command.expected_revision, current.revision
                )
            weekdays = _validated(
                command.definition, tuple(item for item in sessions if item.id != current.id)
            )
            dropped = tuple(day for day in current.iso_weekdays if day not in weekdays)
            if dropped:
                today = await queue_service_day(session, command.organization_id, command.queue_id)
                count, first = await _active_turns(
                    session,
                    command.organization_id,
                    command.queue_id,
                    current.id,
                    today,
                    dropped,
                )
                if count and first is not None:
                    raise QueueSessionHasFutureTurns(current.id, count, first)
            definition = command.definition
            row = (
                (
                    await session.execute(
                        text(
                            f"""
                            UPDATE request_engine.queue_sessions
                               SET display_name = :display_name, iso_weekdays = :weekdays,
                                   starts_at = :starts_at, ends_at = :ends_at,
                                   turn_cap = :turn_cap, remote_opens_at = :remote_opens_at,
                                   updated_by_principal_id = :principal_id,
                                   revision = revision + 1
                             WHERE organization_id = :organization_id AND id = :session_id
                            RETURNING {SESSION_COLUMNS}
                            """
                        ),
                        {
                            "organization_id": command.organization_id,
                            "session_id": current.id,
                            "display_name": definition.display_name,
                            "weekdays": list(weekdays),
                            "starts_at": definition.starts_at,
                            "ends_at": definition.ends_at,
                            "turn_cap": definition.turn_cap,
                            "remote_opens_at": definition.remote_opens_at,
                            "principal_id": command.principal_id,
                        },
                    )
                )
                .mappings()
                .one()
            )
            updated = session_from_row(row)
            await _record(
                session,
                command.organization_id,
                command.principal_id,
                idempotency_id,
                updated,
                "update",
            )
            return updated

    async def remove_session(self, command: RemoveSessionCommand) -> QueueSession:
        fingerprint = command_fingerprint(
            _CAPABILITY,
            {
                "action": "remove",
                "queue_id": command.queue_id,
                "session_id": command.session_id,
                "expected_revision": command.expected_revision,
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
                return session_from_json(cast(dict[str, object], replay["session"]))
            await lock_active_queue(session, command.organization_id, command.queue_id)
            sessions = await load_sessions(
                session, command.organization_id, command.queue_id, lock=True
            )
            current = _require(sessions, command.queue_id, command.session_id)
            if current.revision != command.expected_revision:
                raise QueueSessionRevisionConflict(
                    command.session_id, command.expected_revision, current.revision
                )
            today = await queue_service_day(session, command.organization_id, command.queue_id)
            count, first = await _active_turns(
                session, command.organization_id, command.queue_id, current.id, today, None
            )
            if count and first is not None:
                raise QueueSessionHasFutureTurns(current.id, count, first)
            row = (
                (
                    await session.execute(
                        text(
                            f"""
                            UPDATE request_engine.queue_sessions
                               SET active = false, updated_by_principal_id = :principal_id,
                                   revision = revision + 1
                             WHERE organization_id = :organization_id AND id = :session_id
                            RETURNING {SESSION_COLUMNS}
                            """
                        ),
                        {
                            "organization_id": command.organization_id,
                            "session_id": current.id,
                            "principal_id": command.principal_id,
                        },
                    )
                )
                .mappings()
                .one()
            )
            removed = session_from_row(row)
            await _record(
                session,
                command.organization_id,
                command.principal_id,
                idempotency_id,
                removed,
                "remove",
            )
            return removed


def _require(sessions: tuple[QueueSession, ...], queue_id: UUID, session_id: UUID) -> QueueSession:
    for item in sessions:
        if item.id == session_id:
            return item
    raise QueueSessionNotFound(queue_id, session_id)


async def _record(
    session: AsyncSession,
    organization_id: UUID,
    principal_id: UUID,
    idempotency_id: UUID,
    item: QueueSession,
    action: str,
) -> None:
    payload = session_to_json(item)
    await append_audit(
        session,
        organization_id=organization_id,
        principal_id=principal_id,
        command_name=_CAPABILITY,
        aggregate_kind="QueueSession",
        aggregate_id=item.id,
        idempotency_id=idempotency_id,
        details={"action": action, "session": payload},
    )
    await append_outbox(
        session,
        organization_id=organization_id,
        event_type="queue.session_configured.v1",
        aggregate_kind="QueueSession",
        aggregate_id=item.id,
        payload={
            "queue_id": str(item.queue_id),
            "queue_session_id": str(item.id),
            "action": action,
            "active": item.active,
            "revision": item.revision,
        },
    )
    await complete_idempotency(session, idempotency_id, {"session": payload})
