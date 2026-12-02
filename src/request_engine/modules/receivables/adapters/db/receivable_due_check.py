"""«Still due?» for a payment-reminder step (``SubjectDueCheck`` for ``Receivable``).

Runs inside the Communications step-fire transaction, before the step row is locked: it
locks the receivable row ``FOR UPDATE`` (the same root a payment, cancellation, re-plan
or opt-out locks first), so a concurrent settlement either commits before (the step is
skipped) or waits until the task is written and then cancels it as a pending task.

Skip reasons (same vocabulary as the legacy notices): ``superseded`` (another revision),
``not_pending``, ``unresolved`` (no active Party), ``policy_disabled``, ``opted_out``.
The fresh render_context carries the receivable's current words.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.communications.contracts.communication_preferences import (
    CommunicationPreferences,
)
from request_engine.modules.communications.contracts.notification_programs import DueVerdict
from request_engine.modules.receivables.adapters.db.receivable_state import (
    party_opted_out,
    read_policy_state,
)


class PostgresReceivableDueCheck:
    def __init__(self, preferences: CommunicationPreferences) -> None:
        self._preferences = preferences

    async def still_due(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        source_id: UUID,
        generation: str,
        purpose: str,
    ) -> DueVerdict:
        del purpose
        assert isinstance(transaction, AsyncSession)
        session = transaction
        row = (
            (
                await session.execute(
                    text(
                        """
                        SELECT r.id, r.revision, r.status, r.party_id, r.amount, r.currency,
                               r.concept, r.due_date, r.payment_url,
                               p.display_name, p.active AS party_active
                          FROM request_engine.receivables r
                          LEFT JOIN request_engine.parties p
                            ON p.organization_id = r.organization_id AND p.id = r.party_id
                         WHERE r.organization_id = :org AND r.id = :id
                           FOR UPDATE OF r
                        """
                    ),
                    {"org": organization_id, "id": source_id},
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            return DueVerdict("not_found")
        policy = await read_policy_state(session, organization_id)
        party_id = row["party_id"]
        if str(row["revision"]) != generation:
            return DueVerdict("superseded")
        if row["status"] != "pending":
            return DueVerdict("not_pending")
        if party_id is None or not row["party_active"]:
            return DueVerdict("unresolved")
        if not policy.policy.enabled:
            return DueVerdict("policy_disabled")
        if await party_opted_out(session, organization_id, party_id, self._preferences):
            return DueVerdict("opted_out")
        return DueVerdict(
            None,
            {
                "concept": row["concept"],
                "amount": str(row["amount"]),
                "currency": row["currency"],
                "due_date": row["due_date"].isoformat(),
                "payment_url": row["payment_url"],
                "patient_name": row["display_name"],
                "receivable_id": str(row["id"]),
                "timezone": policy.effective_timezone,
            },
        )
