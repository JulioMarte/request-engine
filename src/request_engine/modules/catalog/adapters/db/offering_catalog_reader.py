from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text

from request_engine.modules.catalog.adapters.db import contextual_location_hints as contextual_hints
from request_engine.modules.catalog.adapters.db import offering_mapping
from request_engine.modules.catalog.application.queries.search_offerings import (
    OfferingSummary,
    SearchOfferingsQuery,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction

_LEGACY_SEARCH_SELECT = """
SELECT o.id,
       o.offering_key,
       o.display_name,
       o.description,
       latest.id AS version_id,
       latest.version,
       latest.duration_minutes,
       latest.bookable,
       latest.requestable,
       latest.public_data,
       latest.attendance_mode
FROM request_engine.offerings AS o
JOIN LATERAL (
    SELECT ov.id,
           ov.version,
           ov.duration_minutes,
           ov.bookable,
           ov.requestable,
           ov.public_data,
           -- F1: the effective booking policy's attendance mode (absent = appointment).
           COALESCE(
               (SELECT pol.booking_policy
                  FROM request_engine.offering_version_booking_policies pol
                 WHERE pol.organization_id = ov.organization_id
                   AND pol.offering_version_id = ov.id
                 ORDER BY pol.revision DESC
                 LIMIT 1),
               ov.booking_policy
           ) ->> 'attendance_mode' AS attendance_mode
    FROM request_engine.offering_versions AS ov
    WHERE ov.organization_id = o.organization_id
      AND ov.offering_id = o.id
    ORDER BY ov.version DESC
    LIMIT 1
) AS latest ON true
"""

_F1_SEARCH_SELECT = """
SELECT o.id,
       o.offering_key,
       o.display_name,
       o.description,
       latest.id AS version_id,
       latest.version,
       latest.duration_minutes,
       latest.bookable,
       latest.requestable,
       latest.public_data,
       latest.attendance_mode,
       base_terms.amount,
       base_terms.currency
FROM request_engine.offerings AS o
JOIN LATERAL (
    SELECT ov.id,
           ov.version,
           ov.duration_minutes,
           ov.bookable,
           ov.requestable,
           ov.public_data,
           -- F1: the effective booking policy's attendance mode (absent = appointment).
           COALESCE(
               (SELECT pol.booking_policy
                  FROM request_engine.offering_version_booking_policies pol
                 WHERE pol.organization_id = ov.organization_id
                   AND pol.offering_version_id = ov.id
                 ORDER BY pol.revision DESC
                 LIMIT 1),
               ov.booking_policy
           ) ->> 'attendance_mode' AS attendance_mode
    FROM request_engine.offering_versions AS ov
    WHERE ov.organization_id = o.organization_id
      AND ov.offering_id = o.id
    ORDER BY ov.version DESC
    LIMIT 1
) AS latest ON true
LEFT JOIN request_engine.offering_version_booking_terms AS base_terms
  ON base_terms.organization_id = o.organization_id
 AND base_terms.offering_version_id = latest.id
"""


class PostgresOfferingCatalogReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def search_offerings(
        self,
        query: SearchOfferingsQuery,
    ) -> tuple[OfferingSummary, ...]:
        async with tenant_transaction(self._session_factory, query.organization_id) as session:
            f1_available = await contextual_hints.f1_schema_available(session)
            if query.location_id is not None and not f1_available:
                return ()

            predicates = ["o.organization_id = :organization_id", "o.active"]
            parameters: dict[str, object] = {
                "organization_id": query.organization_id,
                "limit": query.limit + int(query.include_page_probe),
            }
            if query.search_text is not None and (search_text := query.search_text.strip()):
                predicates.append(
                    "("
                    "o.offering_key ILIKE :search_pattern "
                    "OR o.display_name ILIKE :search_pattern "
                    "OR COALESCE(o.description, '') ILIKE :search_pattern"
                    ")"
                )
                parameters["search_pattern"] = f"%{search_text}%"
            if query.bookable is not None:
                predicates.append("latest.bookable = :bookable")
                parameters["bookable"] = query.bookable
            if query.after_id is not None:
                predicates.append("(o.display_name, o.id) > (:after_display_name, :after_id)")
                parameters["after_display_name"] = query.after_display_name
                parameters["after_id"] = query.after_id
            if query.requestable is not None:
                predicates.append("latest.requestable = :requestable")
                parameters["requestable"] = query.requestable
            if query.location_id is not None:
                effective_at = query.effective_at or datetime.now(UTC)
                predicates.extend(
                    [
                        """
                        EXISTS (
                            SELECT 1
                            FROM request_engine.locations l
                            WHERE l.organization_id = o.organization_id
                              AND l.id = :location_id
                              AND l.active
                        )
                        """,
                        """
                        NOT EXISTS (
                            SELECT 1
                            FROM request_engine.offering_resource_requirements req
                            WHERE req.organization_id = o.organization_id
                              AND req.offering_version_id = latest.id
                              AND NOT EXISTS (
                                  SELECT 1
                                  FROM request_engine.resources r
                                  JOIN request_engine.resource_capability_assignments rca
                                    ON rca.organization_id = r.organization_id
                                   AND rca.resource_id = r.id
                                   AND rca.capability_id = req.capability_id
                                  JOIN request_engine.resource_location_assignments a
                                    ON a.organization_id = r.organization_id
                                   AND a.resource_id = r.id
                                   AND a.location_id = :location_id
                                   AND a.status = 'active'
                                   AND a.effective_during @> CAST(:effective_at AS timestamptz)
                                  WHERE r.organization_id = o.organization_id
                                    AND r.active
                                    AND ((r.capacity_model = 'exclusive' AND req.quantity = 1)
                                         OR (r.capacity_model = 'units'
                                             AND r.capacity_units >= req.quantity))
                              )
                        )
                        """,
                    ]
                )
                parameters["location_id"] = query.location_id
                parameters["effective_at"] = effective_at.astimezone(UTC)

            statement = text(
                (_F1_SEARCH_SELECT if f1_available else _LEGACY_SEARCH_SELECT)
                + "WHERE "
                + "\n  AND ".join(predicates)
                + "\nORDER BY o.display_name, o.id\nLIMIT :limit"
            )
            rows = (await session.execute(statement, parameters)).mappings().all()
        return tuple(offering_mapping.from_row(row, f1_available=f1_available) for row in rows)

    async def get_offering_by_key(
        self,
        organization_id: UUID,
        offering_key: str,
    ) -> OfferingSummary | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            f1_available = await contextual_hints.f1_schema_available(session)
            statement = text(
                (_F1_SEARCH_SELECT if f1_available else _LEGACY_SEARCH_SELECT)
                + """WHERE o.organization_id = :organization_id
  AND o.offering_key = :offering_key
  AND o.active
"""
            )
            row = (
                (
                    await session.execute(
                        statement,
                        {"organization_id": organization_id, "offering_key": offering_key},
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            eligible_location_ids = (
                await contextual_hints.eligible_location_ids(
                    session,
                    organization_id=organization_id,
                    offering_version_id=cast(UUID, row["version_id"]),
                    effective_at=datetime.now(UTC),
                )
                if f1_available
                else None
            )
        return offering_mapping.from_row(
            row,
            f1_available=f1_available,
            eligible_location_ids=eligible_location_ids,
        )
