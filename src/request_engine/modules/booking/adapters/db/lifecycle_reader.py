from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping

from request_engine.modules.booking.contracts.lifecycle import (
    ReleasedReservationSlot,
    ReservationLifecycleSnapshot,
    ReservationNotificationPlan,
)
from request_engine.modules.booking.domain.lifecycle_policy import reservation_lifecycle_policy
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.default_timezone import PLATFORM_DEFAULT_TIMEZONE

LIFECYCLE_SNAPSHOT_COLUMNS = (
    """
r.id, r.offering_version_id, r.subject_party_id, r.location_id,
lower(r.during) AS start_at, upper(r.during) AS end_at,
r.status, r.revision, r.booking_policy_snapshot, r.subject_changed_at,
r.booked_by_contact_channel, r.booked_by_contact_value,
COALESCE(
    (SELECT sl.timezone FROM request_engine.locations sl
     WHERE sl.organization_id = r.organization_id AND sl.id = r.location_id),
    (SELECT so.default_timezone FROM request_engine.organizations so
     WHERE so.id = r.organization_id),
    '"""
    + PLATFORM_DEFAULT_TIMEZONE
    + """'
) AS snapshot_timezone,
(SELECT so.display_name
 FROM request_engine.offering_versions sov
 JOIN request_engine.offerings so
   ON so.organization_id = sov.organization_id AND so.id = sov.offering_id
 WHERE sov.organization_id = r.organization_id AND sov.id = r.offering_version_id
) AS snapshot_service_name,
(SELECT sp.display_name FROM request_engine.parties sp
 WHERE sp.organization_id = r.organization_id AND sp.id = r.subject_party_id
) AS snapshot_patient_name,
(SELECT sl.display_name FROM request_engine.locations sl
 WHERE sl.organization_id = r.organization_id AND sl.id = r.location_id
) AS snapshot_location_name,
(SELECT NULLIF(concat_ws(', ',
        NULLIF(btrim(sl.address_line1), ''),
        NULLIF(btrim(sl.address_line2), ''),
        NULLIF(btrim(sl.locality), ''),
        NULLIF(btrim(sl.administrative_area), '')), '')
 FROM request_engine.locations sl
 WHERE sl.organization_id = r.organization_id AND sl.id = r.location_id
) AS snapshot_location_address,
-- The professional only when the Reservation actively holds exactly one Resource and it
-- is exclusive (one patient at a time). The engine has no person/room kind: a single
-- exclusive room would be named too; two Resources (doctor + room) or a shared
-- ("units") Resource give NULL.
(SELECT CASE
            WHEN count(DISTINCT sc.resource_id) = 1
             AND bool_and(sres.capacity_model = 'exclusive')
            THEN min(NULLIF(btrim(sres.display_name), ''))
        END
 FROM request_engine.capacity_claims sc
 JOIN request_engine.resources sres
   ON sres.organization_id = sc.organization_id AND sres.id = sc.resource_id
 WHERE sc.organization_id = r.organization_id
   AND sc.reservation_id = r.id
   AND sc.status = 'active'
) AS snapshot_resource_name
"""
)


def lifecycle_snapshot_from_row(
    organization_id: UUID, row: RowMapping
) -> ReservationLifecycleSnapshot:
    policy = reservation_lifecycle_policy(cast(dict[str, object], row["booking_policy_snapshot"]))
    return ReservationLifecycleSnapshot(
        organization_id=organization_id,
        reservation_id=cast(UUID, row["id"]),
        offering_version_id=cast(UUID, row["offering_version_id"]),
        subject_party_id=cast(UUID, row["subject_party_id"]),
        location_id=cast(UUID | None, row["location_id"]),
        start_at=cast(datetime, row["start_at"]),
        end_at=cast(datetime, row["end_at"]),
        status=cast(str, row["status"]),
        revision=cast(int, row["revision"]),
        no_show_after_minutes=policy.attendance.no_show_after_minutes,
        timezone=cast(str | None, row.get("snapshot_timezone")),
        subject_changed_at=cast(datetime | None, row.get("subject_changed_at")),
        booked_via="inbound_contact" if row["booked_by_contact_channel"] else "business",
        booked_by_contact_channel=cast(str | None, row["booked_by_contact_channel"]),
        booked_by_contact_value=cast(str | None, row["booked_by_contact_value"]),
        service_name=cast(str | None, row.get("snapshot_service_name")),
        resource_name=cast(str | None, row.get("snapshot_resource_name")),
        location_name=cast(str | None, row.get("snapshot_location_name")),
        location_address=cast(str | None, row.get("snapshot_location_address")),
        patient_name=cast(str | None, row.get("snapshot_patient_name")),
        notification_plan=ReservationNotificationPlan(
            confirmation=policy.communications.confirmation,
            reminders_before_minutes=policy.communications.reminders_before_minutes,
            attendance_confirmation_required=policy.attendance.confirmation_required,
            attendance_request_before_minutes=policy.attendance.attendance_request_before_minutes,
            channel_policy=policy.communications.channel_policy,
        ),
    )


class PostgresReservationLifecycleReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def get_lifecycle_snapshot(
        self,
        organization_id: UUID,
        reservation_id: UUID,
    ) -> ReservationLifecycleSnapshot | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            row = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT """
                            + LIFECYCLE_SNAPSHOT_COLUMNS
                            + """
                            FROM request_engine.reservations r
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
        return lifecycle_snapshot_from_row(organization_id, row)

    async def get_released_slot(
        self,
        organization_id: UUID,
        reservation_id: UUID,
        *,
        event_type: str,
        released_start_at: datetime | None = None,
        released_end_at: datetime | None = None,
        released_location_id: UUID | None = None,
    ) -> ReleasedReservationSlot | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            reservation = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT offering_version_id, location_id, lower(during) AS start_at,
                                   upper(during) AS end_at, booking_policy_snapshot
                            FROM request_engine.reservations
                            WHERE organization_id = :organization_id AND id = :reservation_id
                            """
                        ),
                        {"organization_id": organization_id, "reservation_id": reservation_id},
                    )
                )
                .mappings()
                .first()
            )
            if reservation is None:
                return None
            policy = reservation_lifecycle_policy(
                cast(dict[str, object], reservation["booking_policy_snapshot"])
            )

        if event_type == "reservation.rescheduled.v1":
            if released_start_at is None or released_end_at is None:
                raise ValueError("rescheduled release requires event-time slot coordinates")
            start_at = released_start_at
            end_at = released_end_at
            location_id = released_location_id
        else:
            start_at = cast(datetime, reservation["start_at"])
            end_at = cast(datetime, reservation["end_at"])
            location_id = cast(UUID | None, reservation["location_id"])

        return ReleasedReservationSlot(
            organization_id=organization_id,
            reservation_id=reservation_id,
            offering_version_id=cast(UUID, reservation["offering_version_id"]),
            location_id=location_id,
            start_at=start_at,
            end_at=end_at,
            recovery_enabled=policy.slot_recovery.enabled,
            minimum_lead_minutes=policy.slot_recovery.minimum_lead_minutes,
        )
