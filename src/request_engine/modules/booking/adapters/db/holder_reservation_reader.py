from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping

from request_engine.modules.booking.application.queries.holder_reservations import (
    HolderLastVisit,
    HolderReservation,
    ListHolderReservationsQuery,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.security.inbound_contact import InboundContact

# Parties the sender currently is (current possession of an own contact point) and the
# Parties it represents for appointments.manage. Read-only: a query never attests.
_SENDER_SCOPE = """
WITH me AS (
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
), represented AS (
    SELECT pr.represented_party_id AS party_id
    FROM request_engine.party_representations pr
    JOIN me ON me.party_id = pr.representative_party_id
    JOIN request_engine.parties s
      ON s.organization_id = pr.organization_id AND s.id = pr.represented_party_id
    WHERE pr.organization_id = :organization_id
      AND pr.scope_key = 'appointments.manage'
      AND pr.status = 'active'
      AND pr.valid_from <= clock_timestamp()
      AND pr.valid_until > clock_timestamp()
      AND s.active
)
"""
_MODE = """
    CASE
        WHEN r.subject_party_id IN (SELECT party_id FROM me) THEN 'holder_contact'
        WHEN r.subject_party_id IN (SELECT party_id FROM represented)
            THEN 'party_representation'
        ELSE 'booked_by'
    END
"""
_VISIBLE = """
    (r.subject_party_id IN (SELECT party_id FROM me)
     OR r.subject_party_id IN (SELECT party_id FROM represented)
     OR (r.booked_by_contact_channel = :channel
         AND r.booked_by_contact_value = :value
         AND r.created_at > clock_timestamp() - interval '180 days'
         -- Same rule as the commands: a patient with a number of their own decides;
         -- the booker neither sees nor manages it through booked-by (owner 2026-11-10).
         AND NOT request_engine.party_holds_own_contact(r.organization_id, r.subject_party_id)))
"""


class PostgresHolderReservationReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def list_holder_reservations(
        self, query: ListHolderReservationsQuery
    ) -> tuple[HolderReservation, ...]:
        async with tenant_transaction(self._session_factory, query.organization_id) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            _SENDER_SCOPE
                            + f"""
                            SELECT r.id, r.revision, r.status, lower(r.during) AS start_at,
                                   upper(r.during) AS end_at, r.offering_version_id,
                                   o.offering_key, o.display_name AS offering_display_name,
                                   r.subject_party_id, subj.display_name AS subject_display_name,
                                   r.location_id, {_MODE} AS authority_mode
                            FROM request_engine.reservations r
                            JOIN request_engine.offering_versions ov
                              ON ov.organization_id = r.organization_id
                             AND ov.id = r.offering_version_id
                            JOIN request_engine.offerings o
                              ON o.organization_id = ov.organization_id
                             AND o.id = ov.offering_id
                            JOIN request_engine.parties subj
                              ON subj.organization_id = r.organization_id
                             AND subj.id = r.subject_party_id
                            WHERE r.organization_id = :organization_id
                              AND r.status = 'confirmed'
                              AND lower(r.during) >= :window_start
                              AND lower(r.during) < :window_end
                              AND {_VISIBLE}
                            ORDER BY lower(r.during), r.id
                            LIMIT :limit
                            """
                        ),
                        {
                            "organization_id": query.organization_id,
                            "channel": query.sender.channel,
                            "value": query.sender.normalized_value,
                            "window_start": query.window_start,
                            "window_end": query.window_end,
                            "limit": query.limit,
                        },
                    )
                )
                .mappings()
                .all()
            )
        return tuple(_holder_reservation(row) for row in rows)

    async def list_holder_last_visits(
        self, organization_id: UUID, sender: InboundContact, *, limit: int
    ) -> tuple[HolderLastVisit, ...]:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            _SENDER_SCOPE
                            + f"""
                            , visits AS (
                                SELECT DISTINCT ON (r.subject_party_id, o.id)
                                       r.id, r.offering_version_id, r.subject_party_id,
                                       r.location_id, o.id AS offering_id, o.offering_key,
                                       o.display_name AS offering_display_name,
                                       subj.display_name AS subject_display_name,
                                       {_MODE} AS authority_mode,
                                       v.visited_at
                                FROM request_engine.reservations r
                                JOIN request_engine.offering_versions ov
                                  ON ov.organization_id = r.organization_id
                                 AND ov.id = r.offering_version_id
                                JOIN request_engine.offerings o
                                  ON o.organization_id = ov.organization_id
                                 AND o.id = ov.offering_id
                                JOIN request_engine.parties subj
                                  ON subj.organization_id = r.organization_id
                                 AND subj.id = r.subject_party_id
                                CROSS JOIN LATERAL (
                                    SELECT COALESCE(
                                        (SELECT ra.checked_in_at
                                         FROM request_engine.reservation_attendance ra
                                         WHERE ra.organization_id = r.organization_id
                                           AND ra.reservation_id = r.id),
                                        (SELECT max(qe.completed_at)
                                         FROM request_engine.queue_entries qe
                                         WHERE qe.organization_id = r.organization_id
                                           AND qe.reservation_id = r.id
                                           AND qe.status = 'completed')
                                    ) AS visited_at
                                ) v
                                WHERE r.organization_id = :organization_id
                                  AND v.visited_at IS NOT NULL
                                  AND v.visited_at <= clock_timestamp()
                                  AND {_VISIBLE}
                                ORDER BY r.subject_party_id, o.id, v.visited_at DESC, r.id
                            )
                            SELECT * FROM visits
                            ORDER BY visited_at DESC, id
                            LIMIT :limit
                            """
                        ),
                        {
                            "organization_id": organization_id,
                            "channel": sender.channel,
                            "value": sender.normalized_value,
                            "limit": limit,
                        },
                    )
                )
                .mappings()
                .all()
            )
        return tuple(_last_visit(row) for row in rows)

    async def sender_may_manage(
        self, organization_id: UUID, sender: InboundContact, reservation_id: UUID
    ) -> bool:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            row = (
                await session.execute(
                    text(
                        _SENDER_SCOPE
                        + f"""
                        SELECT 1
                        FROM request_engine.reservations r
                        WHERE r.organization_id = :organization_id
                          AND r.id = :reservation_id
                          AND {_VISIBLE}
                        """
                    ),
                    {
                        "organization_id": organization_id,
                        "channel": sender.channel,
                        "value": sender.normalized_value,
                        "reservation_id": reservation_id,
                    },
                )
            ).first()
        return row is not None


def _holder_reservation(row: RowMapping) -> HolderReservation:
    return HolderReservation(
        reservation_id=cast(UUID, row["id"]),
        revision=int(row["revision"]),
        status=cast(str, row["status"]),
        start_at=cast(datetime, row["start_at"]),
        end_at=cast(datetime, row["end_at"]),
        offering_version_id=cast(UUID, row["offering_version_id"]),
        offering_key=cast(str, row["offering_key"]),
        offering_display_name=cast(str, row["offering_display_name"]),
        subject_party_id=cast(UUID, row["subject_party_id"]),
        subject_display_name=cast(str, row["subject_display_name"]),
        location_id=cast(UUID | None, row["location_id"]),
        authority_mode=cast(str, row["authority_mode"]),
    )


def _last_visit(row: RowMapping) -> HolderLastVisit:
    return HolderLastVisit(
        reservation_id=cast(UUID, row["id"]),
        visited_at=cast(datetime, row["visited_at"]),
        offering_id=cast(UUID, row["offering_id"]),
        offering_version_id=cast(UUID, row["offering_version_id"]),
        offering_key=cast(str, row["offering_key"]),
        offering_display_name=cast(str, row["offering_display_name"]),
        subject_party_id=cast(UUID, row["subject_party_id"]),
        subject_display_name=cast(str, row["subject_display_name"]),
        location_id=cast(UUID | None, row["location_id"]),
        authority_mode=cast(str, row["authority_mode"]),
    )
