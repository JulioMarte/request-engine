"""The worker's payment-notice step (see ``contracts/notices.py``).

``prepare_send`` re-validates under the receivable lock and commits before Communications
writes the task (no lock is held across modules); ``record_notice`` records the task id,
or withdraws it at once when the notice was cancelled in between (paid meanwhile).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text

from request_engine.modules.communications.contracts.communication_preferences import (
    CommunicationPreferences,
)
from request_engine.modules.receivables.adapters.db.receivable_state import (
    party_opted_out,
    read_policy_state,
    withdraw_notices,
)
from request_engine.modules.receivables.contracts.notices import PaymentNoticeDue
from request_engine.platform.db.session import SessionFactory, tenant_transaction

# A reminder that could not go out within a day is no longer worth sending.
NOTICE_LIFETIME = timedelta(days=1)


class PostgresReceivableNoticeWork:
    def __init__(
        self, session_factory: SessionFactory, preferences: CommunicationPreferences
    ) -> None:
        self._session_factory = session_factory
        self._preferences = preferences

    async def prepare_send(
        self, organization_id: UUID, notice_id: UUID, plan_revision: int
    ) -> PaymentNoticeDue | None:
        org = organization_id
        async with tenant_transaction(self._session_factory, org) as session:
            receivable_id = (
                await session.execute(
                    text(
                        "SELECT receivable_id FROM request_engine.receivable_notices "
                        "WHERE organization_id = :org AND id = :id"
                    ),
                    {"org": org, "id": notice_id},
                )
            ).scalar_one_or_none()
            if receivable_id is None:
                return None
            receivable = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT r.id, r.revision, r.status, r.party_id, r.amount,
                                   r.currency, r.concept, r.due_date, r.payment_url,
                                   p.display_name, p.active AS party_active
                              FROM request_engine.receivables r
                              LEFT JOIN request_engine.parties p
                                ON p.organization_id = r.organization_id AND p.id = r.party_id
                             WHERE r.organization_id = :org AND r.id = :id
                               FOR UPDATE OF r
                            """
                        ),
                        {"org": org, "id": receivable_id},
                    )
                )
                .mappings()
                .one()
            )
            notice = (
                (
                    await session.execute(
                        text(
                            "SELECT status, plan_revision, purpose, due_at "
                            "FROM request_engine.receivable_notices "
                            "WHERE organization_id = :org AND id = :id FOR UPDATE"
                        ),
                        {"org": org, "id": notice_id},
                    )
                )
                .mappings()
                .one()
            )
            if notice["status"] != "planned" or int(notice["plan_revision"]) != plan_revision:
                return None
            policy = await read_policy_state(session, org)
            party_id = cast(UUID | None, receivable["party_id"])
            reason = None
            if int(receivable["revision"]) != plan_revision:
                reason = "superseded"
            elif receivable["status"] != "pending":
                reason = "not_pending"
            elif party_id is None or not receivable["party_active"]:
                reason = "unresolved"
            elif not policy.policy.enabled:
                reason = "policy_disabled"
            elif await party_opted_out(session, org, party_id, self._preferences):
                reason = "opted_out"
            if reason is not None:
                await session.execute(
                    text(
                        "UPDATE request_engine.receivable_notices SET status = 'skipped', "
                        "skip_reason = :reason, updated_at = clock_timestamp() "
                        "WHERE organization_id = :org AND id = :id"
                    ),
                    {"org": org, "id": notice_id, "reason": reason},
                )
                return None
            assert party_id is not None
            return PaymentNoticeDue(
                organization_id=org,
                receivable_id=cast(UUID, receivable_id),
                notice_id=notice_id,
                recipient_party_id=party_id,
                purpose=str(notice["purpose"]),
                render_context={
                    "concept": receivable["concept"],
                    "amount": str(receivable["amount"]),
                    "currency": receivable["currency"],
                    "due_date": receivable["due_date"].isoformat(),
                    "payment_url": receivable["payment_url"],
                    "patient_name": receivable["display_name"],
                    "receivable_id": str(receivable_id),
                    "timezone": policy.effective_timezone,
                },
                expires_at=cast(datetime, notice["due_at"]) + NOTICE_LIFETIME,
            )

    async def record_notice(
        self, organization_id: UUID, notice_id: UUID, communication_task_id: UUID | None
    ) -> None:
        org = organization_id
        async with tenant_transaction(self._session_factory, org) as session:
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT receivable_id, status FROM request_engine.receivable_notices "
                            "WHERE organization_id = :org AND id = :id FOR UPDATE"
                        ),
                        {"org": org, "id": notice_id},
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return
            if row["status"] == "planned":
                await session.execute(
                    text(
                        """
                        UPDATE request_engine.receivable_notices
                           SET status = CASE WHEN CAST(:task AS uuid) IS NULL THEN 'skipped'
                                             ELSE 'created' END,
                               skip_reason = CASE WHEN CAST(:task AS uuid) IS NULL
                                                  THEN 'not_deliverable' END,
                               communication_task_id = :task,
                               updated_at = clock_timestamp()
                         WHERE organization_id = :org AND id = :id
                        """
                    ),
                    {"org": org, "id": notice_id, "task": communication_task_id},
                )
                return
            if row["status"] == "cancelled" and communication_task_id is not None:
                # Paid or re-planned while Communications wrote the task: withdraw it.
                await withdraw_notices(session, org, cast(UUID, row["receivable_id"]), [notice_id])
