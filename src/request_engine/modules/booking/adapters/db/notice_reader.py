"""Read-only Booking facts for patient notices (``contracts/patient_notices.py``).

Every read is one short tenant transaction without row locks: the notice intents run
after the authoritative Booking transaction committed and reconcile by deterministic
dedupe keys, so a later change simply produces a later notice generation.
"""

import logging
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.adapters.db.effective_booking_policy import (
    EFFECTIVE_BOOKING_POLICY_SELECT,
)
from request_engine.modules.booking.adapters.db.lifecycle_reader import (
    LIFECYCLE_SNAPSHOT_COLUMNS,
    lifecycle_snapshot_from_row,
)
from request_engine.modules.booking.contracts.patient_notices import (
    FollowUpSource,
    NoticeFactsInvalid,
    ReservationNotice,
    ReservationNoticeContext,
)
from request_engine.modules.booking.domain.errors import BookingConfigurationError
from request_engine.modules.booking.domain.lifecycle_policy import reservation_lifecycle_policy
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.default_timezone import PLATFORM_DEFAULT_TIMEZONE

logger = logging.getLogger(__name__)

# Resources the Reservation holds, or - once cancelled - the claims released last.
_RESOURCE_NAMES = """
COALESCE((
    SELECT array_agg(DISTINCT res.display_name ORDER BY res.display_name)
    FROM request_engine.capacity_claims c
    JOIN request_engine.resources res
      ON res.organization_id = c.organization_id AND res.id = c.resource_id
    WHERE c.organization_id = r.organization_id
      AND c.reservation_id = r.id
      AND (
          c.status = 'active'
          OR (
              r.status = 'cancelled'
              AND c.released_at = (
                  SELECT max(c2.released_at)
                  FROM request_engine.capacity_claims c2
                  WHERE c2.organization_id = r.organization_id
                    AND c2.reservation_id = r.id
              )
          )
      )
), ARRAY[]::text[]) AS resource_names
"""

# A patient notice of an organization with no timezone at all (neither its Location nor
# the organization) is read in the platform's default clock (PLATFORM_DEFAULT_TIMEZONE)
# (every organization today is in the Dominican Republic; audit 2026-12-01: the same
# fallback as Queue's waitlist offers, instead of UTC).
_NOTICE_SELECT = (
    "SELECT "
    + LIFECYCLE_SNAPSHOT_COLUMNS
    + """,
       o.id AS offering_id, o.offering_key, o.display_name AS service_name,
       l.display_name AS location_name,
       COALESCE(l.timezone, org.default_timezone, '"""
    + PLATFORM_DEFAULT_TIMEZONE
    + """') AS timezone,
"""
    + _RESOURCE_NAMES
    + """
FROM request_engine.reservations r
JOIN request_engine.offering_versions ov
  ON ov.organization_id = r.organization_id AND ov.id = r.offering_version_id
JOIN request_engine.offerings o
  ON o.organization_id = ov.organization_id AND o.id = ov.offering_id
JOIN request_engine.organizations org ON org.id = r.organization_id
LEFT JOIN request_engine.locations l
  ON l.organization_id = r.organization_id AND l.id = r.location_id
"""
)


# A return visit of the same Offering is pending or already happened for the subject of
# Reservation alias ``{r}``: a later confirmed Reservation that was not a no-show. Shared
# by the follow-up read and the dispatch-time guard so both apply one definition.
_RETURN_VISIT_PENDING = """
EXISTS (
    SELECT 1
    FROM request_engine.reservations later
    JOIN request_engine.offering_versions later_ov
      ON later_ov.organization_id = later.organization_id
     AND later_ov.id = later.offering_version_id
    JOIN request_engine.offering_versions visit_ov
      ON visit_ov.organization_id = {r}.organization_id
     AND visit_ov.id = {r}.offering_version_id
    LEFT JOIN request_engine.reservation_attendance later_att
      ON later_att.organization_id = later.organization_id
     AND later_att.reservation_id = later.id
    WHERE later.organization_id = {r}.organization_id
      AND later.subject_party_id = {r}.subject_party_id
      AND later_ov.offering_id = visit_ov.offering_id
      AND later.id <> {r}.id
      AND later.status = 'confirmed'
      AND lower(later.during) > lower({r}.during)
      AND later_att.status IS DISTINCT FROM 'no_show'
)
"""

_FOLLOW_UP_SELECT = (
    _NOTICE_SELECT.replace(
        "FROM request_engine.reservations r",
        f""",
        ra.checked_in_at,
        (
            SELECT max(qe.completed_at)
            FROM request_engine.queue_entries qe
            WHERE qe.organization_id = r.organization_id
              AND qe.reservation_id = r.id
              AND qe.status = 'completed'
        ) AS served_at,
        {EFFECTIVE_BOOKING_POLICY_SELECT},
        {_RETURN_VISIT_PENDING.format(r="r")} AS has_later_reservation
        FROM request_engine.reservations r""",
        1,
    )
    + """
LEFT JOIN request_engine.reservation_attendance ra
  ON ra.organization_id = r.organization_id
 AND ra.reservation_id = r.id
"""
)

# The latest attended (checked-in or served) Reservation of the released Reservation's
# subject and Offering that starts before it.
_LATEST_ATTENDED_BEFORE_RELEASED = """
r.id = (
    SELECT v.id
    FROM request_engine.reservations v
    JOIN request_engine.offering_versions vov
      ON vov.organization_id = v.organization_id AND vov.id = v.offering_version_id
    JOIN request_engine.reservations rel
      ON rel.organization_id = v.organization_id AND rel.id = :released_reservation_id
    JOIN request_engine.offering_versions relov
      ON relov.organization_id = rel.organization_id AND relov.id = rel.offering_version_id
    LEFT JOIN request_engine.reservation_attendance va
      ON va.organization_id = v.organization_id AND va.reservation_id = v.id
    WHERE v.organization_id = :organization_id
      AND v.subject_party_id = rel.subject_party_id
      AND vov.offering_id = relov.offering_id
      AND v.id <> rel.id
      AND lower(v.during) < lower(rel.during)
      AND (
          va.checked_in_at IS NOT NULL
          OR EXISTS (
              SELECT 1 FROM request_engine.queue_entries vqe
              WHERE vqe.organization_id = v.organization_id
                AND vqe.reservation_id = v.id
                AND vqe.status = 'completed'
          )
      )
    ORDER BY lower(v.during) DESC, v.id DESC
    LIMIT 1
)
"""


def _notice(organization_id: UUID, row: RowMapping) -> ReservationNotice:
    return ReservationNotice(
        snapshot=lifecycle_snapshot_from_row(organization_id, row),
        context=ReservationNoticeContext(
            offering_id=cast(UUID, row["offering_id"]),
            offering_version_id=cast(UUID, row["offering_version_id"]),
            offering_key=cast(str, row["offering_key"]),
            service_name=cast(str, row["service_name"]),
            location_name=cast(str | None, row["location_name"]),
            timezone=cast(str, row["timezone"]),
            resource_names=tuple(cast(list[str], row["resource_names"])),
        ),
    )


class PostgresReservationNoticeReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def get_notice(
        self, organization_id: UUID, reservation_id: UUID
    ) -> ReservationNotice | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            row = (
                (
                    await session.execute(
                        text(
                            _NOTICE_SELECT + "WHERE r.organization_id = :organization_id "
                            "AND r.id = :reservation_id"
                        ),
                        {"organization_id": organization_id, "reservation_id": reservation_id},
                    )
                )
                .mappings()
                .first()
            )
        return None if row is None else _notice(organization_id, row)

    async def list_closure_affected(
        self,
        organization_id: UUID,
        *,
        location_id: UUID | None,
        resource_id: UUID | None,
        start_at: datetime,
        end_at: datetime,
    ) -> tuple[ReservationNotice, ...]:
        if (location_id is None) == (resource_id is None):
            raise ValueError("exactly one of location_id or resource_id is required")
        scope = (
            "AND r.location_id = :location_id"
            if location_id is not None
            else """
            AND EXISTS (
                SELECT 1 FROM request_engine.capacity_claims c
                WHERE c.organization_id = r.organization_id
                  AND c.reservation_id = r.id
                  AND c.resource_id = :resource_id
                  AND c.status = 'active'
                  AND c.during && tstzrange(:start_at, :end_at, '[)')
            )"""
        )
        async with tenant_transaction(self._session_factory, organization_id) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            _NOTICE_SELECT
                            + """
                            WHERE r.organization_id = :organization_id
                              AND r.status = 'confirmed'
                              AND r.during && tstzrange(:start_at, :end_at, '[)')
                              AND lower(r.during) > clock_timestamp()
                            """
                            + scope
                            + " ORDER BY lower(r.during), r.id"
                        ),
                        {
                            "organization_id": organization_id,
                            "location_id": location_id,
                            "resource_id": resource_id,
                            "start_at": start_at,
                            "end_at": end_at,
                        },
                    )
                )
                .mappings()
                .all()
            )
        notices: list[ReservationNotice] = []
        for row in rows:
            try:
                notices.append(_notice(organization_id, row))
            except BookingConfigurationError:
                # Fail closed for this one notice only: the closure fact still completes
                # and every other covered Reservation is still told.
                logger.warning(
                    "closure_notice_skipped",
                    extra={
                        "organization_id": str(organization_id),
                        "reservation_id": str(row["id"]),
                        "code": "booking_policy_invalid",
                    },
                )
        return tuple(notices)

    async def get_follow_up_source(
        self, organization_id: UUID, reservation_id: UUID
    ) -> FollowUpSource | None:
        return await self._follow_up_source(
            organization_id,
            "r.id = :reservation_id",
            {"reservation_id": reservation_id},
        )

    async def get_follow_up_restore_source(
        self, organization_id: UUID, released_reservation_id: UUID
    ) -> FollowUpSource | None:
        return await self._follow_up_source(
            organization_id,
            _LATEST_ATTENDED_BEFORE_RELEASED,
            {"released_reservation_id": released_reservation_id},
        )

    async def _follow_up_source(
        self, organization_id: UUID, predicate: str, params: dict[str, object]
    ) -> FollowUpSource | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            row = (
                (
                    await session.execute(
                        text(
                            _FOLLOW_UP_SELECT
                            + " WHERE r.organization_id = :organization_id AND "
                            + predicate
                        ),
                        {"organization_id": organization_id, **params},
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        try:
            policy = reservation_lifecycle_policy(cast(dict[str, object], row["booking_policy"]))
            notice = _notice(organization_id, row)
        except BookingConfigurationError as exc:
            raise NoticeFactsInvalid("booking_policy_invalid") from exc
        attended_at = cast(datetime | None, row["checked_in_at"]) or cast(
            datetime | None, row["served_at"]
        )
        return FollowUpSource(
            notice=notice,
            attended_at=attended_at,
            follow_up_after_days=policy.communications.follow_up_after_days,
            has_later_reservation=cast(bool, row["has_later_reservation"]),
        )

    async def get_no_show_notice(
        self, organization_id: UUID, reservation_id: UUID
    ) -> ReservationNotice | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            row = (
                (
                    await session.execute(
                        text(
                            _NOTICE_SELECT
                            + """
                            WHERE r.organization_id = :organization_id
                              AND r.id = :reservation_id
                              AND """
                            + _NO_SHOW_NOTICE_DUE
                        ),
                        {"organization_id": organization_id, "reservation_id": reservation_id},
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        try:
            return _notice(organization_id, row)
        except BookingConfigurationError:
            logger.warning(
                "no_show_notice_skipped",
                extra={
                    "organization_id": str(organization_id),
                    "reservation_id": str(reservation_id),
                    "code": "booking_policy_invalid",
                },
            )
            return None

    async def reservation_for_queue_entry(
        self, organization_id: UUID, queue_entry_id: UUID
    ) -> UUID | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            return cast(
                UUID | None,
                (
                    await session.execute(
                        text(
                            "SELECT reservation_id FROM request_engine.queue_entries "
                            "WHERE organization_id = :organization_id AND id = :queue_entry_id"
                        ),
                        {"organization_id": organization_id, "queue_entry_id": queue_entry_id},
                    )
                ).scalar_one_or_none(),
            )


class PostgresFollowUpRecallGuard:
    """Implements Communications' ``FollowUpRecallGuard`` port (structurally) in the
    dispatching Communications transaction; wired by ``bootstrap/worker.py``."""

    async def return_visit_pending(
        self, transaction: object, *, organization_id: UUID, visit_reservation_id: UUID
    ) -> bool:
        if not isinstance(transaction, AsyncSession):
            raise TypeError("follow-up recall guard transaction must be an AsyncSession")
        return bool(
            (
                await transaction.execute(
                    text(
                        "SELECT "
                        + _RETURN_VISIT_PENDING.format(r="r")
                        + " FROM request_engine.reservations r "
                        "WHERE r.organization_id = :organization_id AND r.id = :reservation_id"
                    ),
                    {"organization_id": organization_id, "reservation_id": visit_reservation_id},
                )
            ).scalar_one_or_none()
        )


# Reservation alias ``r`` sits inside a closure that is still in force: an active
# ``unavailable`` hours exception of its Location, or an active ``unavailable`` schedule
# exception of a Resource it claims, overlapping its time (the same «affected» rule as
# ``list_closure_affected``). A closure does not cancel the appointment (closure offers,
# T4), so the appointment stays ``confirmed`` at its old time until the patient takes
# another one: reminding «le esperamos» for that time is false. The exception is an
# appointment staff explicitly resolved as ``kept`` (it will be attended that day).
_INSIDE_CLOSURE = """
(
    (
        EXISTS (
            SELECT 1 FROM request_engine.location_hours_exceptions lhe
             WHERE lhe.organization_id = r.organization_id
               AND lhe.location_id = r.location_id
               AND lhe.active AND lhe.exception_kind = 'unavailable'
               AND lhe.during && r.during
        )
        OR EXISTS (
            SELECT 1 FROM request_engine.capacity_claims cc
              JOIN request_engine.schedule_exceptions se
                ON se.organization_id = cc.organization_id
               AND se.resource_id = cc.resource_id
               AND se.active AND se.exception_kind = 'unavailable'
               AND se.during && cc.during
             WHERE cc.organization_id = r.organization_id
               AND cc.reservation_id = r.id AND cc.status = 'active'
        )
    )
    AND NOT EXISTS (
        SELECT 1 FROM request_engine.closure_offer_items coi
         WHERE coi.organization_id = r.organization_id
           AND coi.reservation_id = r.id
           AND coi.status = 'resolved' AND coi.resolution = 'kept'
           AND coi.original_start_at = lower(r.during)
    )
)
"""


# The same-day rebook offer after an appointment no-show is due for Reservation alias
# ``r`` (owner decision 2026-11-30; audit 2026-12-01). Shared by the read that creates
# the notice and the dispatch-time guard, so both apply one definition:
# * still ``confirmed`` with attendance ``no_show`` (not cancelled, not checked in);
# * its start is today in its local clock (a move to another day ends it);
# * not inside a closure in force (a closed day is never followed by «no le vimos»);
# * no queue turn linked to it that was not cancelled: the turn owns that visit (waiting
#   or called: the patient is still in line; ``no_show``: the turn's own
#   ``queue_turn_no_show`` tells it; served: the patient came). One message per visit;
# * the patient holds no other confirmed appointment that starts later and no active
#   queue turn (waiting, called or serving) today or later in any queue (a later visit
#   is already planned: «¿le buscamos otro día?» would be noise; round-2 audit).
_NO_SHOW_NOTICE_DUE = (
    """
(
    r.status = 'confirmed'
    AND EXISTS (
        SELECT 1 FROM request_engine.reservation_attendance ns
         WHERE ns.organization_id = r.organization_id
           AND ns.reservation_id = r.id AND ns.status = 'no_show'
    )
    AND (lower(r.during) AT TIME ZONE COALESCE(
            (SELECT nl.timezone FROM request_engine.locations nl
              WHERE nl.organization_id = r.organization_id AND nl.id = r.location_id),
            (SELECT norg.default_timezone FROM request_engine.organizations norg
              WHERE norg.id = r.organization_id),
            '"""
    + PLATFORM_DEFAULT_TIMEZONE
    + """'))::date
        = (clock_timestamp() AT TIME ZONE COALESCE(
            (SELECT nl.timezone FROM request_engine.locations nl
              WHERE nl.organization_id = r.organization_id AND nl.id = r.location_id),
            (SELECT norg.default_timezone FROM request_engine.organizations norg
              WHERE norg.id = r.organization_id),
            '"""
    + PLATFORM_DEFAULT_TIMEZONE
    + """'))::date
    AND NOT EXISTS (
        SELECT 1 FROM request_engine.queue_entries nq
         WHERE nq.organization_id = r.organization_id
           AND nq.reservation_id = r.id AND nq.status <> 'cancelled'
    )
    AND NOT EXISTS (
        SELECT 1 FROM request_engine.reservations nr
          LEFT JOIN request_engine.reservation_attendance nra
            ON nra.organization_id = nr.organization_id AND nra.reservation_id = nr.id
         WHERE nr.organization_id = r.organization_id
           AND nr.subject_party_id = r.subject_party_id
           AND nr.id <> r.id AND nr.status = 'confirmed'
           AND lower(nr.during) > clock_timestamp()
           AND nra.status IS DISTINCT FROM 'no_show'
    )
    AND NOT EXISTS (
        SELECT 1 FROM request_engine.queue_entries nqa
         WHERE nqa.organization_id = r.organization_id
           AND nqa.subject_party_id = r.subject_party_id
           AND nqa.status IN ('waiting', 'called', 'serving')
           AND nqa.service_date >= (clock_timestamp() AT TIME ZONE
                   request_engine.service_queue_timezone(nqa.organization_id,
                                                         nqa.service_queue_id))::date
    )
    AND NOT """
    + _INSIDE_CLOSURE
    + """
)
"""
)


class PostgresNoShowNoticeGuard:
    """Implements Communications' ``NoShowNoticeGuard`` port (structurally) for
    ``appointment_no_show``: the dispatch-time re-check inside the dispatching
    Communications transaction (``_NO_SHOW_NOTICE_DUE``); wired by bootstrap."""

    async def no_show_notice_still_due(
        self, transaction: object, *, organization_id: UUID, source_id: UUID
    ) -> bool:
        if not isinstance(transaction, AsyncSession):
            raise TypeError("no-show notice guard transaction must be an AsyncSession")
        return (
            await transaction.execute(
                text(
                    "SELECT 1 FROM request_engine.reservations r "
                    "WHERE r.organization_id = :organization_id AND r.id = :reservation_id "
                    "AND " + _NO_SHOW_NOTICE_DUE
                ),
                {"organization_id": organization_id, "reservation_id": source_id},
            )
        ).first() is not None


class PostgresAppointmentStepGuard:
    """Implements Communications' ``AppointmentStepGuard`` port (structurally) inside the
    Communications step-fire transaction; wired by bootstrap. It locks the Reservation
    row, the root every cancel / reschedule / subject change locks first, so a step
    either sees the change or writes its task before the change commits (and the
    lifecycle reconcile then stops it as a pending task).

    A step of an appointment inside a closure in force (``_INSIDE_CLOSURE``) is refused
    as ``inside_closure``: the reminders and the attendance request of the original time
    are not sent while the appointment waits for another day. Once it moves, the new
    start is a new generation with its own steps."""

    async def appointment_step_refusal(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        reservation_id: UUID,
        start_at: datetime,
        subject_party_id: UUID,
        subject_changed_at: datetime | None,
    ) -> str | None:
        if not isinstance(transaction, AsyncSession):
            raise TypeError("appointment step guard transaction must be an AsyncSession")
        row = (
            (
                await transaction.execute(
                    text(
                        """
                        SELECT r.status, lower(r.during) AS start_at, r.subject_party_id,
                               r.subject_changed_at, lower(r.during) <= clock_timestamp()
                                   AS started,
                        """
                        + _INSIDE_CLOSURE
                        + """ AS inside_closure
                          FROM request_engine.reservations r
                         WHERE r.organization_id = :organization_id AND r.id = :reservation_id
                           FOR UPDATE OF r
                        """
                    ),
                    {"organization_id": organization_id, "reservation_id": reservation_id},
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            return "not_found"
        if row["status"] != "confirmed":
            return "not_confirmed"
        if row["start_at"] != start_at:
            return "moved"
        if (
            row["subject_party_id"] != subject_party_id
            or row["subject_changed_at"] != subject_changed_at
        ):
            return "subject_changed"
        if row["started"]:
            return "started"
        if row["inside_closure"]:
            return "inside_closure"
        return None
