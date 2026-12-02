"""Client-facing turn reads: one ticket, and the attested holder's turns.

Both go through ``turn_order`` for «ahead» (the single definition, B2) and through the
estimator for the range (``turn_estimate_source``). Reads never attest possession; the
holder is the Party that currently possesses the sender's own number (as the waitlist's
``waitlist_list_mine``). ADR 0030: the sender also sees the turns of the people it
represents (``appointments.manage``) and the turns its number took for someone without a
number of their own. Later-day turns show «ahead» within their day and session, and the
range starts at the session's start or the reported delay.
"""

from datetime import date, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.subject_authority import require_subject_authority
from request_engine.modules.queue.adapters.db.turn_day_start import turn_day_start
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
from request_engine.modules.queue.domain.display import ticket_code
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

# Who may read a turn through the sender's number (ADR 0030, same rule as appointments,
# read-only: nothing is attested): the holder of the patient's own number; a holder
# with a current client-to-client ``appointments.manage`` Representation of the patient
# (the mother of Ana); or the number that took the turn while the patient holds no
# number of their own (joined-by, 180 days).
_SENDER_SEES_TURN = f"""
    (e.subject_party_id IN ({_HOLDER})
     OR (s.active AND e.subject_party_id IN (
         SELECT pr.represented_party_id
           FROM request_engine.party_representations pr
          WHERE pr.organization_id = e.organization_id
            AND pr.representative_party_id IN ({_HOLDER})
            AND pr.scope_key = 'appointments.manage' AND pr.status = 'active'
            AND pr.valid_from <= clock_timestamp() AND pr.valid_until > clock_timestamp()))
     OR (e.joined_contact_point_id IN (
             SELECT jc.id FROM request_engine.party_contact_points jc
              WHERE jc.organization_id = e.organization_id
                AND jc.channel = :channel AND jc.normalized_value = :value)
         AND e.created_at > clock_timestamp() - interval '180 days'
         AND NOT request_engine.party_holds_own_contact(e.organization_id, e.subject_party_id)))
"""

_TICKET_SELECT = """
    SELECT e.id, e.revision, e.service_queue_id, q.display_name AS queue_display_name,
           l.display_name AS location_name, e.subject_party_id,
           s.display_name AS subject_display_name, e.service_date, e.ticket_number,
           e.status, e.arrived_at, e.passed_while_remote_at, e.arrival_lead_minutes,
           h.id AS recall_hold_id, h.condition_kind AS hold_kind, h.until_at AS hold_until_at,
           e.queue_session_id, q.display_code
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
    start = await turn_day_start(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        service_date=service_date,
        queue_session_id=cast(UUID | None, row["queue_session_id"]),
    )
    if status == "waiting" and service_date >= today:
        # A later day too (ADR 0030): «usted es el 12; hay 11 antes en la tanda».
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
            start=start,
            entry_id=cast(UUID, row["id"]),
        )
        if ahead is not None and status == "waiting"
        else TurnEstimate(state="unknown")
    )
    # Only today's told ranges feed the window-change notices.
    if log_via is not None and ahead is not None and service_date == today:
        await log_estimate(
            session,
            organization_id=organization_id,
            queue_id=queue_id,
            queue_entry_id=cast(UUID, row["id"]),
            ahead=ahead,
            estimate=estimate,
            issued_via=log_via,
        )
    display_code = cast(str | None, row["display_code"])
    serving = await now_serving_number(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        service_date=service_date,
        queue_session_id=cast(UUID | None, row["queue_session_id"]),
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
        now_serving_number=serving,
        ahead=ahead,
        estimate=estimate,
        recall_hold_id=cast(UUID | None, row["recall_hold_id"]),
        hold_kind=cast(str | None, row["hold_kind"]),
        hold_until_at=cast(datetime | None, row["hold_until_at"]),
        queue_session_id=cast(UUID | None, row["queue_session_id"]),
        session_display_name=start.session.display_name if start.session is not None else None,
        planned_start_at=start.planned_start_at,
        reported_start_at=start.reported_start_at if start.delayed else None,
        approaching_ahead=policy.approaching_ahead_present,
        approaching_lead_minutes=policy.approaching_lead_minutes,
        missed_turn=policy.missed_turn.value,
        display_code=display_code,
        ticket_code=ticket_code(display_code, int(row["ticket_number"])),
        now_serving_code=ticket_code(display_code, serving) if serving is not None else None,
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
                        text(
                            "SELECT EXISTS (SELECT 1 FROM request_engine.queue_entries e "
                            "JOIN request_engine.parties s ON s.organization_id = "
                            "e.organization_id AND s.id = e.subject_party_id "
                            "WHERE e.organization_id = :organization_id AND e.id = :entry_id "
                            f"AND {_SENDER_SEES_TURN})"
                        ),
                        {
                            "entry_id": queue_entry_id,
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
                               AND {_SENDER_SEES_TURN}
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
