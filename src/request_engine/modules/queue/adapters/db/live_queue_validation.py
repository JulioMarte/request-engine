from dataclasses import dataclass
from datetime import date
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.application.errors import (
    ReservationAlreadyServed,
    ReservationNotToday,
    TenantReferenceNotUsable,
)


async def require_active_subject(
    session: AsyncSession, organization_id: UUID, subject_id: UUID
) -> None:
    row = (
        await session.execute(
            text(
                "SELECT 1 FROM request_engine.parties "
                "WHERE organization_id=:organization_id AND id=:subject_id AND active"
            ),
            {"organization_id": organization_id, "subject_id": subject_id},
        )
    ).first()
    if row is None:
        raise TenantReferenceNotUsable("subject_party_id", subject_id)


async def require_offering(session: AsyncSession, organization_id: UUID, offering_id: UUID) -> None:
    row = (
        await session.execute(
            text(
                "SELECT 1 FROM request_engine.offerings "
                "WHERE organization_id=:organization_id AND id=:offering_id AND active"
            ),
            {"organization_id": organization_id, "offering_id": offering_id},
        )
    ).first()
    if row is None:
        raise TenantReferenceNotUsable("offering_id", offering_id)


async def require_active_workload(
    session: AsyncSession, organization_id: UUID, workload_id: UUID | None
) -> None:
    if workload_id is None:
        return
    row = (
        await session.execute(
            text(
                "SELECT 1 FROM request_engine.operational_workload_classifications "
                "WHERE organization_id=:organization_id AND id=:workload_id AND active"
            ),
            {"organization_id": organization_id, "workload_id": workload_id},
        )
    ).first()
    if row is None:
        raise TenantReferenceNotUsable("expected_workload_classification_id", workload_id)


# The appointment was booked for a visitador médico (booking ``reservations.visit_kind``,
# 2026-11-20): admitted, its turn is a ``visitor`` turn ordered by the doctor's rule.
MEDICAL_VISITOR_VISIT = "medical_visitor"


@dataclass(frozen=True, slots=True)
class ReservationMatch:
    offering_id: UUID
    visit_kind: str


async def require_reservation_match(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_id: UUID,
    reservation_id: UUID,
    subject_party_id: UUID,
    queue_location_id: UUID | None,
    queue_offering_id: UUID | None,
    service_date: date,
) -> ReservationMatch:
    """The appointment a queue entry links to: the subject's, confirmed, at the queue's
    location/offering and on the turn's day.

    Every path that links a Reservation to a QueueEntry (``queue.check_in`` and
    ``queue.join``) goes through here. The day rule (live bug 2026-11-20: tomorrow's
    appointment entered today's line) compares the start of the appointment, read in the
    queue's timezone (``service_queue_timezone``: location, else org, else platform default),
    with the turn's service day, which is today for every arrival: early or late the same
    day is accepted, any other day is ``ReservationNotToday``.
    """

    row = (
        (
            await session.execute(
                text(
                    "SELECT r.subject_party_id,r.location_id,ov.offering_id,r.visit_kind,"
                    "(lower(r.during) AT TIME ZONE request_engine.service_queue_timezone("
                    ":organization_id,:queue_id))::date AS local_date "
                    "FROM request_engine.reservations r "
                    "JOIN request_engine.offering_versions ov "
                    "ON ov.organization_id=r.organization_id AND ov.id=r.offering_version_id "
                    "WHERE r.organization_id=:organization_id AND r.id=:reservation_id "
                    "AND r.status='confirmed' FOR SHARE OF r"
                ),
                {
                    "organization_id": organization_id,
                    "queue_id": queue_id,
                    "reservation_id": reservation_id,
                },
            )
        )
        .mappings()
        .first()
    )
    if row is None or row["subject_party_id"] != subject_party_id:
        raise TenantReferenceNotUsable("reservation_id", reservation_id)
    if queue_location_id is not None and row["location_id"] != queue_location_id:
        raise TenantReferenceNotUsable("reservation_id", reservation_id)
    offering_id = cast(UUID, row["offering_id"])
    if queue_offering_id is not None and offering_id != queue_offering_id:
        raise TenantReferenceNotUsable("reservation_id", reservation_id)
    local_date = cast(date, row["local_date"])
    if local_date != service_date:
        raise ReservationNotToday(reservation_id, local_date, service_date)
    return ReservationMatch(offering_id=offering_id, visit_kind=cast(str, row["visit_kind"]))


async def ensure_reservation_not_served(
    session: AsyncSession, organization_id: UUID, reservation_id: UUID
) -> None:
    """Refuse admission of a reservation whose visit already completed in any queue.

    A QueueEntry reaches ``completed`` only through the delivery-owned
    serving -> completed transition that also completes its ServiceSession, so
    a completed entry is the served-visit fact. Concurrent entries of the same
    reservation in different queues stay allowed (Day Board multi-queue
    ambiguity contract); only re-admission after the visit was served is not.
    """
    row = (
        await session.execute(
            text(
                "SELECT 1 FROM request_engine.queue_entries "
                "WHERE organization_id=:organization_id AND reservation_id=:reservation_id "
                "AND status='completed' LIMIT 1"
            ),
            {"organization_id": organization_id, "reservation_id": reservation_id},
        )
    ).first()
    if row is not None:
        raise ReservationAlreadyServed(reservation_id)
