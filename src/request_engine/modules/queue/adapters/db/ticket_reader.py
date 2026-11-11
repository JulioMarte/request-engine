"""Client-facing turn reads: one ticket, and the attested holder's turns.

Both go through ``turn_order`` for «ahead» (the single definition, B2) and through the
estimator for the range (``turn_estimate_source``). Reads never attest possession; the
holder is the Party that currently possesses the sender's own number (as the waitlist's
``waitlist_list_mine``), and client-to-client Representations do not reach turns yet.
"""

from datetime import date, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.subject_authority import require_subject_authority
from request_engine.modules.queue.adapters.db.turn_estimate_log import log_estimate
from request_engine.modules.queue.adapters.db.turn_estimate_source import estimate_for_entry
from request_engine.modules.queue.adapters.db.turn_order import (
    entries_ahead,
    now_serving_number,
    queue_service_day,
)
from request_engine.modules.queue.adapters.db.turn_policy_store import load_turn_policy
from request_engine.modules.queue.application.errors import (
    QueueEntryNotFound,
    SubjectAuthorityRequired,
)
from request_engine.modules.queue.contracts.turns import QueueTicket, TurnEstimate, TurnsAhead
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.security.inbound_contact import InboundContact

MAX_HOLDER_TICKETS = 20

_HOLDER = """
    SELECT cp.party_id
    FROM request_engine.party_contact_points cp
    JOIN request_engine.parties p
      ON p.organization_id = cp.organization_id AND p.id = cp.party_id
    WHERE cp.organization_id = :organization_id
      AND cp.channel = :channel
      AND cp.normalized_value = :value
      AND cp.possession_verified_at IS NOT NULL
      AND request_engine.contact_possession_is_current(
              cp.possession_method, cp.possession_last_attested_at)
      AND cp.active
      AND cp.belongs_to_party_id IS NULL
      AND p.active
"""

_TICKET_SELECT = """
    SELECT e.id, e.revision, e.service_queue_id, q.display_name AS queue_display_name,
           l.display_name AS location_name, e.subject_party_id,
           s.display_name AS subject_display_name, e.service_date, e.ticket_number,
           e.status, e.arrived_at, e.passed_while_remote_at, e.arrival_lead_minutes,
           h.id AS recall_hold_id, h.condition_kind AS hold_kind, h.until_at AS hold_until_at
      FROM request_engine.queue_entries e
      JOIN request_engine.service_queues q
        ON q.organization_id = e.organization_id AND q.id = e.service_queue_id
      LEFT JOIN request_engine.locations l
        ON l.organization_id = q.organization_id AND l.id = q.location_id
      JOIN request_engine.parties s
        ON s.organization_id = e.organization_id AND s.id = e.subject_party_id
      LEFT JOIN LATERAL (
          SELECT id, condition_kind, until_at
            FROM request_engine.queue_entry_recall_holds
           WHERE organization_id = e.organization_id AND queue_entry_id = e.id
             AND released_at IS NULL
             AND (condition_kind <> 'until_time' OR until_at > clock_timestamp())
           ORDER BY created_at DESC, id DESC
           LIMIT 1
      ) h ON e.status = 'waiting'
"""


async def build_ticket(
    session: AsyncSession, organization_id: UUID, row: RowMapping, *, log_via: str | None = None
) -> QueueTicket:
    """One turn as its client sees it; ``log_via`` records the range as told."""

    queue_id = cast(UUID, row["service_queue_id"])
    service_date = cast(date, row["service_date"])
    status = cast(str, row["status"])
    today = await queue_service_day(session, organization_id, queue_id)
    policy = (await load_turn_policy(session, organization_id, queue_id)).policy
    ahead: TurnsAhead | None = None
    if status == "waiting" and service_date == today:
        counted = await entries_ahead(
            session,
            organization_id=organization_id,
            queue_id=queue_id,
            service_date=service_date,
            entry_id=cast(UUID, row["id"]),
            policy=policy,
        )
        ahead = TurnsAhead(total=counted.total, on_site=counted.on_site, remote=counted.remote)
    elif status in ("called", "serving"):
        ahead = TurnsAhead(total=0, on_site=0, remote=0)
    estimate = (
        await estimate_for_entry(
            session,
            organization_id=organization_id,
            queue_id=queue_id,
            service_date=service_date,
            ahead=ahead,
            policy=policy,
        )
        if ahead is not None and status == "waiting"
        else TurnEstimate(state="unknown")
    )
    if log_via is not None and ahead is not None:
        await log_estimate(
            session,
            organization_id=organization_id,
            queue_id=queue_id,
            queue_entry_id=cast(UUID, row["id"]),
            ahead=ahead,
            estimate=estimate,
            issued_via=log_via,
        )
    return QueueTicket(
        queue_entry_id=cast(UUID, row["id"]),
        revision=int(row["revision"]),
        queue_id=queue_id,
        queue_display_name=cast(str, row["queue_display_name"]),
        location_name=cast(str | None, row["location_name"]),
        subject_party_id=cast(UUID, row["subject_party_id"]),
        subject_display_name=cast(str, row["subject_display_name"]),
        service_date=service_date,
        ticket_number=int(row["ticket_number"]),
        status=status,
        present=row["arrived_at"] is not None,
        passed_while_remote=row["passed_while_remote_at"] is not None,
        now_serving_number=await now_serving_number(
            session, organization_id=organization_id, queue_id=queue_id, service_date=service_date
        ),
        ahead=ahead,
        estimate=estimate,
        recall_hold_id=cast(UUID | None, row["recall_hold_id"]),
        hold_kind=cast(str | None, row["hold_kind"]),
        hold_until_at=cast(datetime | None, row["hold_until_at"]),
    )


class PostgresTicketReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def ticket(
        self,
        organization_id: UUID,
        principal_id: UUID,
        queue_entry_id: UUID,
        *,
        allow_subject_override: bool,
        inbound_contact: InboundContact | None,
    ) -> QueueTicket:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            row = (
                (
                    await session.execute(
                        text(
                            _TICKET_SELECT
                            + " WHERE e.organization_id = :organization_id AND e.id = :entry_id"
                        ),
                        {"organization_id": organization_id, "entry_id": queue_entry_id},
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise QueueEntryNotFound(None, queue_entry_id)
            subject = cast(UUID, row["subject_party_id"])
            if inbound_contact is not None:
                held = (
                    await session.execute(
                        text(f"SELECT :subject IN ({_HOLDER})"),
                        {
                            "subject": subject,
                            "organization_id": organization_id,
                            "channel": inbound_contact.channel,
                            "value": inbound_contact.normalized_value,
                        },
                    )
                ).scalar_one()
                if held is not True:
                    raise SubjectAuthorityRequired(subject, "queue.manage")
            else:
                await require_subject_authority(
                    session,
                    organization_id=organization_id,
                    principal_id=principal_id,
                    subject_party_id=subject,
                    scope_key="queue.manage",
                    allow_operator_override=allow_subject_override,
                    lock_authority=False,
                )
            # Only a range told to the client through their channel is a told estimate.
            return await build_ticket(
                session,
                organization_id,
                row,
                log_via="ticket_read" if inbound_contact is not None else None,
            )

    async def holder_tickets(
        self, organization_id: UUID, sender: InboundContact
    ) -> tuple[QueueTicket, ...]:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            _TICKET_SELECT
                            + f"""
                             WHERE e.organization_id = :organization_id
                               AND e.status IN ('waiting', 'called', 'serving')
                               AND e.subject_party_id IN ({_HOLDER})
                               AND e.service_date >= (
                                   clock_timestamp() AT TIME ZONE
                                   request_engine.service_queue_timezone(
                                       e.organization_id, e.service_queue_id)
                               )::date
                             ORDER BY e.service_date, e.admitted_at, e.id
                             LIMIT :limit
                            """
                        ),
                        {
                            "organization_id": organization_id,
                            "channel": sender.channel,
                            "value": sender.normalized_value,
                            "limit": MAX_HOLDER_TICKETS,
                        },
                    )
                )
                .mappings()
                .all()
            )
            return tuple(
                [
                    await build_ticket(session, organization_id, row, log_via="ticket_read")
                    for row in rows
                ]
            )
