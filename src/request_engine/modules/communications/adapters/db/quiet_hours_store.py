"""Organization quiet hours: configure, read, and the dispatch-time resolution.

Configure follows the channel-policy protocol: current ``communications.configure``
standing authority and ``operations.manage_profile`` Representation inside the
transaction BEFORE the idempotency lookup, optimistic revision (0 = unconfigured),
row lock FOR UPDATE or the unique organization key for the first writer, one audit row.
"""

from datetime import time
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.communications.application.commands.set_quiet_hours import (
    DEFAULT_QUIET_HOURS,
    QuietHoursQuery,
    QuietHoursState,
    SetQuietHoursCommand,
)
from request_engine.modules.communications.application.errors import QuietHoursRevisionConflict
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.db.tenant_principal_authority_reader import (
    require_current_tenant_capability,
)
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.security.operational_authority import (
    MANAGE_OPERATIONAL_PROFILE_SCOPE,
    require_principal_serialized_operational_authority,
)

_CAPABILITY = "communications.set_quiet_hours"


async def current_quiet_hours(session: AsyncSession, organization_id: UUID) -> QuietHoursState:
    """The organization's setting, or the enabled 21:00-07:00 default when absent."""

    row = (
        (
            await session.execute(
                text(
                    "SELECT enabled, local_start, local_end, timezone, revision "
                    "FROM request_engine.organization_quiet_hours "
                    "WHERE organization_id = :organization_id"
                ),
                {"organization_id": organization_id},
            )
        )
        .mappings()
        .first()
    )
    return DEFAULT_QUIET_HOURS if row is None else _state(row)


class PostgresQuietHoursStore:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def read_quiet_hours(self, query: QuietHoursQuery) -> QuietHoursState:
        async with tenant_transaction(self._session_factory, query.organization_id) as session:
            await require_current_tenant_capability(
                session,
                organization_id=query.organization_id,
                principal_id=query.principal_id,
                capability="communications.read_configuration",
            )
            await require_principal_serialized_operational_authority(
                session,
                organization_id=query.organization_id,
                principal_id=query.principal_id,
                authority_party_id=query.authority_party_id,
                scope_key=MANAGE_OPERATIONAL_PROFILE_SCOPE,
            )
            return await current_quiet_hours(session, query.organization_id)

    async def set_quiet_hours(self, command: SetQuietHoursCommand) -> QuietHoursState:
        fingerprint = command_fingerprint(
            _CAPABILITY,
            {
                "authority_party_id": command.authority_party_id,
                "enabled": command.enabled,
                "local_start": command.local_start.isoformat(),
                "local_end": command.local_end.isoformat(),
                "timezone": command.timezone,
                "expected_revision": command.expected_revision,
            },
        )
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            await require_current_tenant_capability(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability="communications.configure",
            )
            authority = await require_principal_serialized_operational_authority(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                authority_party_id=command.authority_party_id,
                scope_key=MANAGE_OPERATIONAL_PROFILE_SCOPE,
            )
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability=_CAPABILITY,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return _state_from_json(cast(dict[str, object], replay["state"]))
            state = await _upsert(session, command)
            await append_audit(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                command_name=_CAPABILITY,
                aggregate_kind="OrganizationQuietHours",
                aggregate_id=command.organization_id,
                idempotency_id=idempotency_id,
                details={
                    "authority": authority.audit_details(),
                    **_state_to_json(state),
                },
            )
            await complete_idempotency(session, idempotency_id, {"state": _state_to_json(state)})
            return state


async def _upsert(session: AsyncSession, command: SetQuietHoursCommand) -> QuietHoursState:
    params = {
        "organization_id": command.organization_id,
        "enabled": command.enabled,
        "local_start": command.local_start,
        "local_end": command.local_end,
        "timezone": command.timezone,
    }
    current = (
        await session.execute(
            text(
                "SELECT revision FROM request_engine.organization_quiet_hours "
                "WHERE organization_id = :organization_id FOR UPDATE"
            ),
            {"organization_id": command.organization_id},
        )
    ).scalar_one_or_none()
    if current is None:
        if command.expected_revision != 0:
            raise QuietHoursRevisionConflict(command.expected_revision, 0)
        row = (
            (
                await session.execute(
                    text(
                        """
                        INSERT INTO request_engine.organization_quiet_hours (
                            organization_id, enabled, local_start, local_end, timezone,
                            revision
                        ) VALUES (
                            :organization_id, :enabled, :local_start, :local_end, :timezone, 1
                        )
                        ON CONFLICT (organization_id) DO NOTHING
                        RETURNING enabled, local_start, local_end, timezone, revision
                        """
                    ),
                    params,
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            # A concurrent first writer won the unique key; never overwrite it.
            observed = (
                await session.execute(
                    text(
                        "SELECT revision FROM request_engine.organization_quiet_hours "
                        "WHERE organization_id = :organization_id"
                    ),
                    {"organization_id": command.organization_id},
                )
            ).scalar_one_or_none()
            raise QuietHoursRevisionConflict(
                command.expected_revision, int(observed) if observed is not None else 0
            )
        return _state(row)
    if command.expected_revision != int(current):
        raise QuietHoursRevisionConflict(command.expected_revision, int(current))
    row = (
        (
            await session.execute(
                text(
                    """
                    UPDATE request_engine.organization_quiet_hours
                    SET enabled = :enabled, local_start = :local_start,
                        local_end = :local_end, timezone = :timezone,
                        revision = revision + 1
                    WHERE organization_id = :organization_id
                    RETURNING enabled, local_start, local_end, timezone, revision
                    """
                ),
                params,
            )
        )
        .mappings()
        .one()
    )
    return _state(row)


def _state(row: RowMapping) -> QuietHoursState:
    return QuietHoursState(
        configured=True,
        enabled=bool(row["enabled"]),
        local_start=cast(time, row["local_start"]),
        local_end=cast(time, row["local_end"]),
        timezone=cast(str | None, row["timezone"]),
        revision=int(row["revision"]),
    )


def _state_to_json(state: QuietHoursState) -> dict[str, object]:
    return {
        "configured": state.configured,
        "enabled": state.enabled,
        "local_start": state.local_start.isoformat(),
        "local_end": state.local_end.isoformat(),
        "timezone": state.timezone,
        "revision": state.revision,
    }


def _state_from_json(value: dict[str, object]) -> QuietHoursState:
    return QuietHoursState(
        configured=cast(bool, value["configured"]),
        enabled=cast(bool, value["enabled"]),
        local_start=time.fromisoformat(cast(str, value["local_start"])),
        local_end=time.fromisoformat(cast(str, value["local_end"])),
        timezone=cast(str | None, value["timezone"]),
        revision=cast(int, value["revision"]),
    )
