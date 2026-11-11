from datetime import date
from typing import cast
from uuid import UUID

from sqlalchemy import text

from request_engine.modules.queue.adapters.db.queue_entry_codec import queue_entry_from_row
from request_engine.modules.queue.adapters.db.subject_authority import require_subject_authority
from request_engine.modules.queue.adapters.db.turn_order import (
    entries_ahead as count_entries_ahead,
)
from request_engine.modules.queue.adapters.db.turn_policy_store import load_turn_policy
from request_engine.modules.queue.application.errors import QueueNotFound
from request_engine.modules.queue.contracts.service_queue import (
    QueueEntry,
    QueueEntryStatus,
    QueueStatus,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction


class PostgresServiceQueueReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def get_queue_status(
        self,
        organization_id: UUID,
        principal_id: UUID,
        queue_id: UUID,
        subject_party_id: UUID,
        allow_subject_override: bool,
    ) -> QueueStatus:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            await require_subject_authority(
                session,
                organization_id=organization_id,
                principal_id=principal_id,
                subject_party_id=subject_party_id,
                scope_key="queue.manage",
                allow_operator_override=allow_subject_override,
                lock_authority=False,
            )

            queue_row = (
                (
                    await session.execute(
                        text(
                            """
                        SELECT id AS queue_id, queue_key, display_name
                        FROM request_engine.service_queues
                        WHERE organization_id = :organization_id
                          AND id = :queue_id
                        """
                        ),
                        {"organization_id": organization_id, "queue_id": queue_id},
                    )
                )
                .mappings()
                .first()
            )
            if queue_row is None:
                raise QueueNotFound(queue_id)

            entry_row = (
                (
                    await session.execute(
                        text(
                            """
                        SELECT id, service_queue_id, subject_party_id, status,
                               admitted_at, called_at, revision, ticket_number,
                               service_date, arrived_at
                        FROM request_engine.queue_entries
                        WHERE organization_id = :organization_id
                          AND service_queue_id = :queue_id
                          AND subject_party_id = :subject_party_id
                          AND status IN ('waiting', 'called', 'serving')
                          AND service_date >= (
                              clock_timestamp() AT TIME ZONE
                              request_engine.service_queue_timezone(organization_id, :queue_id)
                          )::date
                        ORDER BY service_date, admitted_at, id
                        LIMIT 1
                        """
                        ),
                        {
                            "organization_id": organization_id,
                            "queue_id": queue_id,
                            "subject_party_id": subject_party_id,
                        },
                    )
                )
                .mappings()
                .first()
            )

            entry: QueueEntry | None = None
            entries_ahead: int | None = None
            if entry_row is not None:
                entry = queue_entry_from_row(entry_row)

                if entry.status is QueueEntryStatus.WAITING:
                    policy = (await load_turn_policy(session, organization_id, queue_id)).policy
                    entries_ahead = (
                        await count_entries_ahead(
                            session,
                            organization_id=organization_id,
                            queue_id=queue_id,
                            service_date=cast(date, entry_row["service_date"]),
                            entry_id=entry.id,
                            policy=policy,
                        )
                    ).total
                elif entry.status in (QueueEntryStatus.CALLED, QueueEntryStatus.SERVING):
                    entries_ahead = 0

        return QueueStatus(
            queue_id=cast(UUID, queue_row["queue_id"]),
            queue_key=cast(str, queue_row["queue_key"]),
            display_name=cast(str, queue_row["display_name"]),
            entry=entry,
            entries_ahead=entries_ahead,
        )
