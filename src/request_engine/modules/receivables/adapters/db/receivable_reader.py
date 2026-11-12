"""Receivable reads: staff list/detail, the attested holder's own pending amounts, policy."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text

from request_engine.modules.communications.contracts.notification_programs import (
    NotificationScheduler,
)
from request_engine.modules.receivables.adapters.db.receivable_state import (
    RECEIVABLE_COLUMNS,
    RECEIVABLE_FROM,
    load_receivable,
    planned_notices,
    read_policy_state,
    receivable_from_row,
)
from request_engine.modules.receivables.application.commands import (
    Receivable,
    ReceivableListQuery,
    ReceivablePage,
    ReminderPolicyState,
)
from request_engine.modules.receivables.application.errors import ReceivableNotFound
from request_engine.platform.db.session import SessionFactory, actor_transaction
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.inbound_contact import InboundContact

# The Parties the sender currently IS (current possession of an own contact point).
# Representations (a parent, a tutor) do not open someone else's debts here.
_SENDER_PARTIES = """
    SELECT cp.party_id
      FROM request_engine.party_contact_points cp
      JOIN request_engine.parties p ON p.organization_id = cp.organization_id
                                   AND p.id = cp.party_id
     WHERE cp.organization_id = :org AND cp.channel = :channel
       AND cp.normalized_value = :value
       AND cp.possession_verified_at IS NOT NULL
       AND request_engine.contact_possession_is_current(
               cp.possession_method, cp.possession_last_attested_at)
       AND cp.active AND cp.belongs_to_party_id IS NULL AND p.active
"""


class PostgresReceivableReader:
    def __init__(self, session_factory: SessionFactory, scheduler: NotificationScheduler) -> None:
        self._session_factory = session_factory
        self._scheduler = scheduler

    async def list_receivables(
        self, actor: ActorContext, query: ReceivableListQuery
    ) -> ReceivablePage:
        if not 1 <= query.limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        org = actor.organization_id
        async with actor_transaction(self._session_factory, actor) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            f"""
                            SELECT {RECEIVABLE_COLUMNS} {RECEIVABLE_FROM}
                             WHERE r.organization_id = :org
                               AND (CAST(:status AS text) IS NULL OR r.status = :status)
                               AND (CAST(:party AS uuid) IS NULL OR r.party_id = :party)
                               AND (NOT :unresolved OR r.party_id IS NULL)
                               AND (CAST(:due_from AS date) IS NULL OR r.due_date >= :due_from)
                               AND (CAST(:due_to AS date) IS NULL OR r.due_date <= :due_to)
                               AND (CAST(:after AS uuid) IS NULL OR (r.due_date, r.id) > (
                                   SELECT due_date, id FROM request_engine.receivables
                                    WHERE organization_id = :org AND id = :after))
                             ORDER BY r.due_date, r.id
                             LIMIT :page
                            """
                        ),
                        {
                            "org": org,
                            "status": None if query.status is None else query.status.value,
                            "party": query.party_id,
                            "unresolved": query.unresolved_only,
                            "due_from": query.due_from,
                            "due_to": query.due_to,
                            "after": query.after,
                            "page": query.limit + 1,
                        },
                    )
                )
                .mappings()
                .all()
            )
            page = rows[: query.limit]
            notices = await planned_notices(
                session, org, [row["id"] for row in page], self._scheduler
            )
        items = tuple(receivable_from_row(row, notices.get(row["id"], ())) for row in page)
        return ReceivablePage(
            items=items,
            next_after=items[-1].receivable_id if len(rows) > query.limit else None,
        )

    async def read_receivable(self, actor: ActorContext, receivable_id: UUID) -> Receivable:
        async with actor_transaction(self._session_factory, actor) as session:
            view = await load_receivable(
                session, actor.organization_id, receivable_id, self._scheduler
            )
        if view is None:
            raise ReceivableNotFound(receivable_id)
        return view

    async def list_mine(
        self, actor: ActorContext, sender: InboundContact, limit: int
    ) -> tuple[Receivable, ...]:
        org = actor.organization_id
        async with actor_transaction(self._session_factory, actor) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            f"""
                            SELECT {RECEIVABLE_COLUMNS} {RECEIVABLE_FROM}
                             WHERE r.organization_id = :org AND r.status = 'pending'
                               AND r.party_id IN ({_SENDER_PARTIES})
                             ORDER BY r.due_date, r.id
                             LIMIT :limit
                            """
                        ),
                        {
                            "org": org,
                            "channel": sender.channel,
                            "value": sender.normalized_value,
                            "limit": limit,
                        },
                    )
                )
                .mappings()
                .all()
            )
        return tuple(receivable_from_row(row) for row in rows)

    async def read_policy(self, actor: ActorContext) -> ReminderPolicyState:
        async with actor_transaction(self._session_factory, actor) as session:
            return await read_policy_state(session, actor.organization_id)
