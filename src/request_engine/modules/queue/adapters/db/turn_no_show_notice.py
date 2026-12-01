"""The same-day rebook offer after the desk marks a called turn «no vino» (owner, 2026-11-30).

Queue decides whether the notice is due from its own facts; Communications dedupes it per
turn (``max_per_purpose = 1``) and delivers it over WhatsApp; Channels writes the
blame-free text and the assistant offers the days with room when the patient answers.

Due only while all of these hold, read after ``queue.mark_no_show`` committed:

* the turn is still ``no_show`` and was not closed by the end-of-day close (that one runs
  the next day: «the same day» is over);
* its service day is today in the queue's timezone;
* the patient has no other active turn (waiting, called or serving) today or later and
  no confirmed appointment that starts later: a next visit is already planned,
  «¿le buscamos otro día?» would be noise (audit 2026-12-01, both modules in round 2);
* nothing says the office was closed: no release fact of a closed day for the turn and no
  active ``unavailable`` exception of the queue's Location or professional overlapping the
  time between the call and now (a closed day is never followed by «no le vimos»).

A cancelled turn (team or patient) is never ``no_show``, so it is never told. The same
conditions are re-checked when the message is about to be sent (``PostgresTurnNoShowGuard``).
"""

from datetime import date, datetime, timedelta
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.contracts.turn_notices import TurnNotice
from request_engine.modules.queue.domain.display import ticket_code
from request_engine.platform.db.session import SessionFactory, tenant_transaction

NO_SHOW = "queue_turn_no_show"
# Told regardless of the per-turn cap (Communications' OUTSIDE_CAP); one per turn.
_UNCAPPED_TURN_CAP = 10

_DUE_SELECT = """
    SELECT e.id, e.subject_party_id, e.ticket_number, e.service_date, e.queue_session_id,
           qs.display_name AS session_display_name,
           q.id AS queue_id, q.display_name AS queue_display_name, q.display_code,
           l.display_name AS location_name,
           request_engine.service_queue_timezone(q.organization_id, q.id) AS tz
      FROM request_engine.queue_entries e
      JOIN request_engine.service_queues q
        ON q.organization_id = e.organization_id AND q.id = e.service_queue_id
      LEFT JOIN request_engine.locations l
        ON l.organization_id = q.organization_id AND l.id = q.location_id
      LEFT JOIN request_engine.queue_sessions qs
        ON qs.organization_id = e.organization_id AND qs.id = e.queue_session_id
     WHERE e.organization_id = :organization_id AND e.id = :entry_id AND"""

# Due conditions on turn ``e`` of queue ``q`` (shared by the read that creates the notice
# and the dispatch-time guard ``PostgresTurnNoShowGuard``, one definition).
_DUE_WHERE = """
       e.status = 'no_show' AND e.day_closed_at IS NULL
       AND e.service_date = (clock_timestamp() AT TIME ZONE
               request_engine.service_queue_timezone(q.organization_id, q.id))::date
       AND NOT EXISTS (
           SELECT 1 FROM request_engine.queue_entries other
            WHERE other.organization_id = e.organization_id
              AND other.subject_party_id = e.subject_party_id
              AND other.id <> e.id
              AND other.status IN ('waiting', 'called', 'serving')
              AND other.service_date >= e.service_date)
       AND NOT EXISTS (
           SELECT 1 FROM request_engine.reservations fr
             LEFT JOIN request_engine.reservation_attendance fra
               ON fra.organization_id = fr.organization_id AND fra.reservation_id = fr.id
            WHERE fr.organization_id = e.organization_id
              AND fr.subject_party_id = e.subject_party_id
              AND fr.id IS DISTINCT FROM e.reservation_id
              AND fr.status = 'confirmed'
              AND lower(fr.during) > clock_timestamp()
              AND fra.status IS DISTINCT FROM 'no_show')
       AND NOT EXISTS (
           SELECT 1 FROM request_engine.queue_entry_releases r
            WHERE r.organization_id = e.organization_id AND r.queue_entry_id = e.id)
       AND NOT EXISTS (
           SELECT 1 FROM request_engine.location_hours_exceptions lhe
            WHERE lhe.organization_id = q.organization_id AND lhe.location_id = q.location_id
              AND lhe.active AND lhe.exception_kind = 'unavailable'
              AND lhe.during && tstzrange(
                  COALESCE(e.called_at, clock_timestamp()), clock_timestamp(), '[]'))
       AND NOT EXISTS (
           SELECT 1 FROM request_engine.schedule_exceptions se
            WHERE se.organization_id = q.organization_id AND se.resource_id = q.resource_id
              AND se.active AND se.exception_kind = 'unavailable'
              AND se.during && tstzrange(
                  COALESCE(e.called_at, clock_timestamp()), clock_timestamp(), '[]'))
    """
_DUE = text(_DUE_SELECT + _DUE_WHERE)


class PostgresTurnNoShowNotice:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def no_show_notice(
        self, organization_id: UUID, queue_entry_id: UUID
    ) -> TurnNotice | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            row = (
                (
                    await session.execute(
                        _DUE, {"organization_id": organization_id, "entry_id": queue_entry_id}
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        day = cast(date, row["service_date"])
        timezone = cast(str, row["tz"])
        session_id = cast(UUID | None, row["queue_session_id"])
        ticket = int(row["ticket_number"])
        display_code = cast(str | None, row["display_code"])
        return TurnNotice(
            organization_id=organization_id,
            queue_entry_id=queue_entry_id,
            recipient_party_id=cast(UUID, row["subject_party_id"]),
            purpose=NO_SHOW,
            max_per_purpose=1,
            max_auto_per_turn=_UNCAPPED_TURN_CAP,
            render_context={
                "queue_id": str(row["queue_id"]),
                "queue_display_name": cast(str, row["queue_display_name"]),
                "location_name": cast(str | None, row["location_name"]),
                "timezone": timezone,
                "service_date": day.isoformat(),
                "queue_entry_id": str(queue_entry_id),
                "ticket_number": ticket,
                "display_code": display_code,
                "ticket_code": ticket_code(display_code, ticket),
                "queue_session_id": str(session_id) if session_id else None,
                "session_display_name": cast(str | None, row["session_display_name"]),
            },
            # «The same day»: useful until the end of the turn's day (local).
            expires_at=datetime.combine(
                day + timedelta(days=1), datetime.min.time(), ZoneInfo(timezone)
            ),
        )


class PostgresTurnNoShowGuard:
    """Implements Communications' ``NoShowNoticeGuard`` port (structurally) for
    ``queue_turn_no_show``: the dispatch-time re-check (same ``_DUE_WHERE``) inside the
    dispatching Communications transaction; wired by bootstrap."""

    async def no_show_notice_still_due(
        self, transaction: object, *, organization_id: UUID, source_id: UUID
    ) -> bool:
        if not isinstance(transaction, AsyncSession):
            raise TypeError("turn no-show guard transaction must be an AsyncSession")
        return (
            await transaction.execute(
                text(
                    "SELECT 1 FROM request_engine.queue_entries e "
                    "JOIN request_engine.service_queues q "
                    "ON q.organization_id = e.organization_id AND q.id = e.service_queue_id "
                    "WHERE e.organization_id = :organization_id AND e.id = :entry_id AND"
                    + _DUE_WHERE
                ),
                {"organization_id": organization_id, "entry_id": source_id},
            )
        ).first() is not None
