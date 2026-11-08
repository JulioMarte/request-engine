"""Read-only Booking facts for patient notices (``contracts/patient_notices.py``).

Every read is one short tenant transaction without row locks: the notice intents run
after the authoritative Booking transaction committed and reconcile by deterministic
dedupe keys, so a later change simply produces a later notice generation.
"""

from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping

from request_engine.modules.booking.adapters.db.effective_booking_policy import (
    EFFECTIVE_BOOKING_POLICY_SELECT,
)
from request_engine.modules.booking.adapters.db.lifecycle_reader import (
    LIFECYCLE_SNAPSHOT_COLUMNS,
    lifecycle_snapshot_from_row,
)
from request_engine.modules.booking.contracts.patient_notices import (
    FollowUpSource,
    ReservationNotice,
    ReservationNoticeContext,
)
from request_engine.modules.booking.domain.lifecycle_policy import reservation_lifecycle_policy
from request_engine.platform.db.session import SessionFactory, tenant_transaction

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

_NOTICE_SELECT = (
    "SELECT "
    + LIFECYCLE_SNAPSHOT_COLUMNS
    + """,
       o.id AS offering_id, o.offering_key, o.display_name AS service_name,
       l.display_name AS location_name,
       COALESCE(l.timezone, org.default_timezone, 'UTC') AS timezone,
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
        return tuple(_notice(organization_id, row) for row in rows)

    async def get_follow_up_source(
        self, organization_id: UUID, reservation_id: UUID
    ) -> FollowUpSource | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            row = (
                (
                    await session.execute(
                        text(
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
                                EXISTS (
                                    SELECT 1
                                    FROM request_engine.reservations later
                                    JOIN request_engine.offering_versions later_ov
                                      ON later_ov.organization_id = later.organization_id
                                     AND later_ov.id = later.offering_version_id
                                    WHERE later.organization_id = r.organization_id
                                      AND later.subject_party_id = r.subject_party_id
                                      AND later_ov.offering_id = ov.offering_id
                                      AND later.id <> r.id
                                      AND later.status = 'confirmed'
                                      AND lower(later.during) > lower(r.during)
                                ) AS has_later_reservation
                                FROM request_engine.reservations r""",
                                1,
                            )
                            + """
                            LEFT JOIN request_engine.reservation_attendance ra
                              ON ra.organization_id = r.organization_id
                             AND ra.reservation_id = r.id
                            WHERE r.organization_id = :organization_id
                              AND r.id = :reservation_id
                            """
                        ),
                        {"organization_id": organization_id, "reservation_id": reservation_id},
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        policy = reservation_lifecycle_policy(cast(dict[str, object], row["booking_policy"]))
        attended_at = cast(datetime | None, row["checked_in_at"]) or cast(
            datetime | None, row["served_at"]
        )
        return FollowUpSource(
            notice=_notice(organization_id, row),
            attended_at=attended_at,
            follow_up_after_days=policy.communications.follow_up_after_days,
            has_later_reservation=cast(bool, row["has_later_reservation"]),
        )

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
