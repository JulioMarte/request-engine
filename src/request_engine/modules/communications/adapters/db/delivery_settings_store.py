"""Organization delivery settings: replace, read, and the in-transaction resolution.

Replace follows the quiet-hours protocol: current ``communications.configure`` standing
authority and ``operations.manage_profile`` Representation inside the transaction BEFORE
the idempotency lookup, optimistic revision (0 = unconfigured), row lock FOR UPDATE or
the primary key for the first writer, one audit row.
"""

import json
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.communications.application.commands.replace_delivery_settings import (
    DeliverySettingsQuery,
    DeliverySettingsState,
    ReplaceDeliverySettingsCommand,
)
from request_engine.modules.communications.application.errors import SettingsRevisionConflict
from request_engine.modules.communications.domain.delivery_settings import (
    DEFAULT_DELIVERY_SETTINGS,
    DeliverySettings,
    delivery_settings_from_data,
)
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

_SCOPE = "communications.replace_delivery_settings"
_AGGREGATE = "OrganizationDeliverySettings"


async def current_delivery_settings(
    session: AsyncSession, organization_id: UUID
) -> DeliverySettingsState:
    row = (
        await session.execute(
            text(
                "SELECT settings, revision FROM request_engine.organization_delivery_settings "
                "WHERE organization_id = :org"
            ),
            {"org": organization_id},
        )
    ).first()
    if row is None:
        return DeliverySettingsState(False, DEFAULT_DELIVERY_SETTINGS, 0)
    return DeliverySettingsState(True, delivery_settings_from_data(row[0]), int(row[1]))


class PostgresDeliverySettingsStore:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def read_delivery_settings(self, query: DeliverySettingsQuery) -> DeliverySettingsState:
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
            return await current_delivery_settings(session, query.organization_id)

    async def replace_delivery_settings(
        self, command: ReplaceDeliverySettingsCommand, settings: DeliverySettings
    ) -> DeliverySettingsState:
        document = settings.as_data()
        fingerprint = command_fingerprint(
            _SCOPE,
            {
                "authority_party_id": command.authority_party_id,
                "settings": document,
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
                capability=_SCOPE,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return DeliverySettingsState(
                    True,
                    delivery_settings_from_data(replay["settings"]),
                    cast(int, replay["revision"]),
                )
            revision = await _write(session, command, document)
            await append_audit(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                command_name=_SCOPE,
                aggregate_kind=_AGGREGATE,
                aggregate_id=command.organization_id,
                idempotency_id=idempotency_id,
                details={
                    "authority": authority.audit_details(),
                    "settings": document,
                    "revision": revision,
                },
            )
            await complete_idempotency(
                session, idempotency_id, {"settings": document, "revision": revision}
            )
            return DeliverySettingsState(True, settings, revision)


async def _write(
    session: AsyncSession, command: ReplaceDeliverySettingsCommand, document: dict[str, object]
) -> int:
    params = {
        "org": command.organization_id,
        "settings": json.dumps(document),
        "principal": command.principal_id,
    }
    current = (
        await session.execute(
            text(
                "SELECT revision FROM request_engine.organization_delivery_settings "
                "WHERE organization_id = :org FOR UPDATE"
            ),
            {"org": command.organization_id},
        )
    ).scalar_one_or_none()
    if current is None:
        if command.expected_revision != 0:
            raise SettingsRevisionConflict(_AGGREGATE, command.expected_revision, 0)
        inserted = (
            await session.execute(
                text(
                    """
                    INSERT INTO request_engine.organization_delivery_settings
                        (organization_id, settings, revision, updated_by_principal_id)
                    VALUES (:org, CAST(:settings AS jsonb), 1, :principal)
                    ON CONFLICT (organization_id) DO NOTHING
                    RETURNING revision
                    """
                ),
                params,
            )
        ).scalar_one_or_none()
        if inserted is None:  # a concurrent first writer won; never overwrite it
            raise SettingsRevisionConflict(_AGGREGATE, command.expected_revision, 1)
        return int(inserted)
    if command.expected_revision != int(current):
        raise SettingsRevisionConflict(_AGGREGATE, command.expected_revision, int(current))
    return int(
        (
            await session.execute(
                text(
                    """
                    UPDATE request_engine.organization_delivery_settings
                       SET settings = CAST(:settings AS jsonb), revision = revision + 1,
                           updated_by_principal_id = :principal,
                           updated_at = clock_timestamp()
                     WHERE organization_id = :org
                    RETURNING revision
                    """
                ),
                params,
            )
        ).scalar_one()
    )
