"""One admission of a turn under the service-queue lock (``queue.join``, ``queue.issue_turn``).

Callers have already resolved who may act for the subject. This step plans the day and
the session (``turn_admission.plan_turn_day``), validates the appointment of an arrival
with ``reservation_id`` (F8), enforces one active turn per subject, queue and day, the
remote caps, and inserts the entry (the number comes from the day or session counter in
the same INSERT). Lock order: service queue -> intake control -> (reservation FOR SHARE)
-> counter row (inside the INSERT) -> attendance.
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.arrival_attendance import (
    record_reservation_arrival,
)
from request_engine.modules.queue.adapters.db.day_close import close_past_service_days
from request_engine.modules.queue.adapters.db.intake_control_store import (
    require_queue_accepting_intake,
)
from request_engine.modules.queue.adapters.db.live_queue_locking import lock_active_queue
from request_engine.modules.queue.adapters.db.live_queue_validation import (
    MEDICAL_VISITOR_VISIT,
    ensure_reservation_not_served,
    require_reservation_match,
)
from request_engine.modules.queue.adapters.db.queue_entry_codec import (
    QUEUE_ENTRY_COLUMNS,
    queue_entry_from_row,
)
from request_engine.modules.queue.adapters.db.turn_admission import (
    TurnDayPlan,
    plan_turn_day,
    require_remote_turn_admissible,
)
from request_engine.modules.queue.adapters.db.turn_order import queue_service_day
from request_engine.modules.queue.adapters.db.turn_policy_store import load_turn_policy
from request_engine.modules.queue.application.errors import (
    AlreadyInQueue,
    TenantReferenceNotUsable,
)
from request_engine.modules.queue.contracts.service_queue import QueueEntry
from request_engine.platform.security.inbound_contact import InboundContact


@dataclass(frozen=True, slots=True)
class TurnAdmission:
    organization_id: UUID
    queue_id: UUID
    subject_party_id: UUID
    presence: str
    requested_date: date | None
    requested_session_id: UUID | None
    joined_via: str
    reservation_id: UUID | None = None
    offering_id: UUID | None = None
    arrival_lead_minutes: int | None = None
    contact_point_id: UUID | None = None
    # The attested sender whose number the per-number cap counts (None for the desk).
    sender: InboundContact | None = None
    by_desk: bool = False
    # F8: an arrival with the appointment of today (holder mode).
    appointment_must_be_today: bool = False


@dataclass(frozen=True, slots=True)
class AdmittedTurn:
    entry: QueueEntry
    plan: TurnDayPlan
    attendance_recorded: bool
    # The appointment of this arrival was booked for a visitador médico (2026-11-20).
    visitor_appointment: bool = False


async def admit_turn(session: AsyncSession, admission: TurnAdmission) -> AdmittedTurn:
    organization_id, queue_id = admission.organization_id, admission.queue_id
    queue = await lock_active_queue(session, organization_id, queue_id)
    await require_queue_accepting_intake(
        session, organization_id=organization_id, service_queue_id=queue_id
    )
    today = await queue_service_day(session, organization_id, queue_id)
    await close_past_service_days(session, organization_id, queue_id, today)
    policy = (await load_turn_policy(session, organization_id, queue_id)).policy
    plan = await plan_turn_day(
        session,
        organization_id=organization_id,
        queue_id=queue_id,
        today=today,
        requested_date=admission.requested_date,
        requested_session_id=admission.requested_session_id,
        presence=admission.presence,
        policy=policy,
    )
    visitor_appointment = False
    if admission.reservation_id is not None:
        visitor_appointment = await _require_appointment(
            session,
            admission,
            plan,
            cast(UUID | None, queue["location_id"]),
            cast(UUID | None, queue["offering_id"]),
        )
    await _ensure_no_active_turn(session, admission, plan.service_date)
    if admission.presence == "remote":
        await require_remote_turn_admissible(
            session,
            organization_id=organization_id,
            queue_id=queue_id,
            plan=plan,
            policy=policy,
            sender=admission.sender,
            by_desk=admission.by_desk,
        )
    row = (
        (
            await session.execute(
                text(
                    f"""
                    INSERT INTO request_engine.queue_entries (
                        organization_id, service_queue_id, subject_party_id,
                        reservation_id, offering_id, arrived_at, admitted_at,
                        service_date, queue_session_id, joined_presence, joined_via,
                        joined_contact_point_id, arrival_lead_minutes
                    )
                    SELECT :organization_id, :queue_id, :subject_party_id,
                           :reservation_id, :offering_id,
                           CASE WHEN :presence = 'on_site' THEN transition.at END,
                           transition.at, :service_date, :session_id, :presence, :joined_via,
                           :contact_point_id, :arrival_lead_minutes
                      FROM (SELECT clock_timestamp() AS at) AS transition
                    RETURNING {QUEUE_ENTRY_COLUMNS}
                    """
                ),
                {
                    "organization_id": organization_id,
                    "queue_id": queue_id,
                    "subject_party_id": admission.subject_party_id,
                    "reservation_id": admission.reservation_id,
                    "offering_id": admission.offering_id,
                    "presence": admission.presence,
                    "service_date": plan.service_date,
                    "session_id": plan.session_id,
                    "joined_via": admission.joined_via,
                    "contact_point_id": admission.contact_point_id,
                    "arrival_lead_minutes": admission.arrival_lead_minutes,
                },
            )
        )
        .mappings()
        .one()
    )
    attendance = False
    if admission.presence == "on_site":
        attendance = await record_reservation_arrival(
            session, organization_id, admission.reservation_id
        )
    return AdmittedTurn(
        entry=queue_entry_from_row(row),
        plan=plan,
        attendance_recorded=attendance,
        visitor_appointment=visitor_appointment,
    )


async def _require_appointment(
    session: AsyncSession,
    admission: TurnAdmission,
    plan: TurnDayPlan,
    queue_location_id: UUID | None,
    queue_offering_id: UUID | None,
) -> bool:
    """Validate the appointment of an arrival; True when it is a visitador médico's."""

    reservation_id = cast(UUID, admission.reservation_id)
    match = await require_reservation_match(
        session,
        organization_id=admission.organization_id,
        reservation_id=reservation_id,
        subject_party_id=admission.subject_party_id,
        queue_location_id=queue_location_id,
        queue_offering_id=queue_offering_id,
    )
    await ensure_reservation_not_served(session, admission.organization_id, reservation_id)
    if admission.appointment_must_be_today:
        starts = (
            await session.execute(
                text(
                    "SELECT lower(during) FROM request_engine.reservations "
                    "WHERE organization_id = :organization_id AND id = :reservation_id"
                ),
                {"organization_id": admission.organization_id, "reservation_id": reservation_id},
            )
        ).scalar_one()
        local_day = cast(datetime, starts).astimezone(ZoneInfo(plan.timezone)).date()
        if local_day != plan.service_date:
            raise TenantReferenceNotUsable("reservation_id", reservation_id)
    return match.visit_kind == MEDICAL_VISITOR_VISIT


async def _ensure_no_active_turn(
    session: AsyncSession, admission: TurnAdmission, service_date: date
) -> None:
    existing = (
        await session.execute(
            text(
                """
                SELECT 1
                  FROM request_engine.queue_entries
                 WHERE organization_id = :organization_id
                   AND service_queue_id = :queue_id
                   AND subject_party_id = :subject_party_id
                   AND service_date = :service_date
                   AND status IN ('waiting', 'called', 'serving')
                 LIMIT 1
                """
            ),
            {
                "organization_id": admission.organization_id,
                "queue_id": admission.queue_id,
                "subject_party_id": admission.subject_party_id,
                "service_date": service_date,
            },
        )
    ).first()
    if existing is not None:
        raise AlreadyInQueue(admission.queue_id, admission.subject_party_id)
