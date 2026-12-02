"""Replace a queue's waiting-room screen settings (``queue_display_settings_set``).

READ     exact Party authority (``operations.manage_supply``) inside the transaction,
         then idempotency/replay;
LOCK     the ``service_queues`` row ``FOR UPDATE`` -- the first lock of every admission,
         so a turn is numbered under the old or the new ``ticket_numbering``, never half;
VALIDATE revision CAS; the doctor (``resource_id``) is an active Resource of this
         organization; the display code is not shown by another active queue (the
         partial unique index ``service_queues_display_code_uq`` is the backstop for two
         concurrent writers on different queues);
WRITE    the five columns (the revision trigger steps exactly once); an identical
         request writes nothing and keeps the revision;
EMIT     audit + PII-free ``service_queue.display_settings_changed.v1`` outbox fact.
"""

from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.application.commands.set_queue_display_settings import (
    QueueDisplaySettingsState,
    SetQueueDisplaySettingsCommand,
)
from request_engine.modules.queue.application.errors import (
    QueueDisplayCodeTaken,
    QueueNotFound,
    ServiceQueueRevisionConflict,
    TenantReferenceNotUsable,
)
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.outbox.postgres import append_outbox
from request_engine.platform.security.operational_authority import (
    MANAGE_CONTEXTUAL_SUPPLY_SCOPE,
    require_operational_authority,
)

_CAPABILITY = "queue.set_display_settings"
CHANGED_EVENT = "service_queue.display_settings_changed.v1"
_UNIQUE_CODE = "service_queues_display_code_uq"
_COLUMNS = (
    "id, resource_id, display_code, room_label, ticket_numbering, display_names, active, revision"
)


class PostgresQueueDisplaySettingsCommands:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def set_queue_display_settings(
        self, command: SetQueueDisplaySettingsCommand
    ) -> QueueDisplaySettingsState:
        settings = command.settings
        fingerprint = command_fingerprint(
            _CAPABILITY,
            {
                "authority_party_id": command.authority_party_id,
                "queue_id": command.queue_id,
                "expected_revision": command.expected_revision,
                "resource_id": command.resource_id,
                "display_code": settings.display_code,
                "room_label": settings.room_label,
                "ticket_numbering": settings.ticket_numbering.value,
                "display_names": settings.display_names.value,
            },
        )
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            authority = await require_operational_authority(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                authority_party_id=command.authority_party_id,
                scope_key=MANAGE_CONTEXTUAL_SUPPLY_SCOPE,
            )
            idem, replay = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability=_CAPABILITY,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return _state_from_json(cast(dict[str, object], replay["service_queue"]))
            current = _state(await _lock_queue(session, command))
            if current.revision != command.expected_revision:
                raise ServiceQueueRevisionConflict(
                    command.queue_id, command.expected_revision, current.revision
                )
            if command.resource_id is not None:
                await _require_active_resource(session, command)
            if current.active and settings.display_code is not None:
                await require_display_code_free(
                    session, command.organization_id, command.queue_id, settings.display_code
                )
            state = current
            if _desired(command) != _settings_of(current):
                state = await _write(session, command)
                await append_audit(
                    session,
                    organization_id=command.organization_id,
                    principal_id=command.principal_id,
                    command_name=_CAPABILITY,
                    aggregate_kind="ServiceQueue",
                    aggregate_id=command.queue_id,
                    idempotency_id=idem,
                    details={
                        "authority": authority.audit_details(),
                        "previous": _settings_json(current),
                        "settings": _settings_json(state),
                        "previous_revision": current.revision,
                        "new_revision": state.revision,
                    },
                )
                await append_outbox(
                    session,
                    organization_id=command.organization_id,
                    event_type=CHANGED_EVENT,
                    aggregate_kind="ServiceQueue",
                    aggregate_id=command.queue_id,
                    payload={"queue_id": str(state.queue_id), "revision": state.revision},
                )
            await complete_idempotency(session, idem, {"service_queue": _state_to_json(state)})
            return state


async def _lock_queue(session: AsyncSession, command: SetQueueDisplaySettingsCommand) -> RowMapping:
    row = (
        (
            await session.execute(
                text(
                    f"SELECT {_COLUMNS} FROM request_engine.service_queues "
                    "WHERE organization_id = :organization_id AND id = :queue_id FOR UPDATE"
                ),
                {"organization_id": command.organization_id, "queue_id": command.queue_id},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise QueueNotFound(command.queue_id)
    return row


async def _require_active_resource(
    session: AsyncSession, command: SetQueueDisplaySettingsCommand
) -> None:
    active = (
        await session.execute(
            text(
                "SELECT active FROM request_engine.resources "
                "WHERE organization_id = :organization_id AND id = :resource_id"
            ),
            {"organization_id": command.organization_id, "resource_id": command.resource_id},
        )
    ).scalar_one_or_none()
    if active is not True:
        raise TenantReferenceNotUsable("resource", cast(UUID, command.resource_id))


async def require_display_code_free(
    session: AsyncSession, organization_id: UUID, queue_id: UUID, display_code: str
) -> None:
    """No other active queue of the organization shows ``display_code``."""

    taken = (
        await session.execute(
            text(
                "SELECT 1 FROM request_engine.service_queues "
                "WHERE organization_id = :organization_id AND display_code = :code "
                "AND active AND id <> :queue_id LIMIT 1"
            ),
            {"organization_id": organization_id, "code": display_code, "queue_id": queue_id},
        )
    ).first()
    if taken is not None:
        raise QueueDisplayCodeTaken(queue_id, display_code)


async def _write(
    session: AsyncSession, command: SetQueueDisplaySettingsCommand
) -> QueueDisplaySettingsState:
    settings = command.settings
    try:
        row = (
            (
                await session.execute(
                    text(
                        f"""
                        UPDATE request_engine.service_queues
                           SET resource_id = :resource_id, display_code = :display_code,
                               room_label = :room_label, ticket_numbering = :ticket_numbering,
                               display_names = :display_names
                         WHERE organization_id = :organization_id AND id = :queue_id
                        RETURNING {_COLUMNS}
                        """
                    ),
                    {
                        "organization_id": command.organization_id,
                        "queue_id": command.queue_id,
                        "resource_id": command.resource_id,
                        "display_code": settings.display_code,
                        "room_label": settings.room_label,
                        "ticket_numbering": settings.ticket_numbering.value,
                        "display_names": settings.display_names.value,
                    },
                )
            )
            .mappings()
            .one()
        )
    except IntegrityError as exc:
        if _UNIQUE_CODE in str(exc.orig) and settings.display_code is not None:
            raise QueueDisplayCodeTaken(command.queue_id, settings.display_code) from None
        raise
    return _state(row)


def _desired(command: SetQueueDisplaySettingsCommand) -> tuple[object, ...]:
    settings = command.settings
    return (
        command.resource_id,
        settings.display_code,
        settings.room_label,
        settings.ticket_numbering.value,
        settings.display_names.value,
    )


def _settings_of(state: QueueDisplaySettingsState) -> tuple[object, ...]:
    return (
        state.resource_id,
        state.display_code,
        state.room_label,
        state.ticket_numbering,
        state.display_names,
    )


def _state(row: RowMapping) -> QueueDisplaySettingsState:
    return QueueDisplaySettingsState(
        queue_id=cast(UUID, row["id"]),
        resource_id=cast(UUID | None, row["resource_id"]),
        display_code=cast(str | None, row["display_code"]),
        room_label=cast(str | None, row["room_label"]),
        ticket_numbering=cast(str, row["ticket_numbering"]),
        display_names=cast(str, row["display_names"]),
        active=cast(bool, row["active"]),
        revision=cast(int, row["revision"]),
    )


def _settings_json(state: QueueDisplaySettingsState) -> dict[str, object]:
    return {
        "resource_id": str(state.resource_id) if state.resource_id else None,
        "display_code": state.display_code,
        "room_label": state.room_label,
        "ticket_numbering": state.ticket_numbering,
        "display_names": state.display_names,
    }


def _state_to_json(state: QueueDisplaySettingsState) -> dict[str, object]:
    return {
        **_settings_json(state),
        "queue_id": str(state.queue_id),
        "active": state.active,
        "revision": state.revision,
    }


def _state_from_json(value: dict[str, object]) -> QueueDisplaySettingsState:
    resource_id = value.get("resource_id")
    return QueueDisplaySettingsState(
        queue_id=UUID(cast(str, value["queue_id"])),
        resource_id=UUID(cast(str, resource_id)) if resource_id is not None else None,
        display_code=cast(str | None, value.get("display_code")),
        room_label=cast(str | None, value.get("room_label")),
        ticket_numbering=cast(str, value["ticket_numbering"]),
        display_names=cast(str, value["display_names"]),
        active=cast(bool, value["active"]),
        revision=cast(int, value["revision"]),
    )
