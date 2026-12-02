"""Reservation communications after Booking has committed a lifecycle fact (N1).

* The booking **confirmation** is written right away (a task, as before).
* **Reminders**, the **attendance request** and the **unanswered-attendance call** are
  steps of one notification occurrence (program ``appointments.reminders``, subject
  ``Reservation`` + id, generation = start + subject, ``appointment_due_checks``): the
  task is written when the step fires, after Booking confirms the appointment is still
  confirmed, at the same start, for the same patient. A new start or subject is a new
  generation (the old steps and their pending tasks are cancelled); a cancellation or a
  non-confirmed snapshot stops the occurrence.
* Pending tasks the current state makes stale (including tasks written eagerly before
  N1) are cancelled exactly as before (``_cancel_stale_pending_for_reservation``).

Observable identity is kept: tasks are ``source_kind = Reservation``, ``source_id`` =
the reservation, ``not_before`` = the nominal instant, the historical dedupe keys
(``reservation:{id}:reminder:{m}:{start}{subject}:v1`` ...), the service channel policy
and the same render context. Reminders and attendance requests still go up to 15 min
early, never late (the step fires early; the per-instant offset is seeded by the step
id instead of the task id).
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.contracts.lifecycle import ReservationLifecycleSnapshot
from request_engine.modules.communications.adapters.db.appointment_due_checks import (
    REMINDERS_PROGRAM,
    RESERVATION_SOURCE_KIND,
    appointment_generation,
)
from request_engine.modules.communications.adapters.db.delivery_settings_store import (
    current_delivery_settings,
)
from request_engine.modules.communications.adapters.db.notification_scheduler import (
    PostgresNotificationScheduler,
)
from request_engine.modules.communications.adapters.db.task_store import (
    CommunicationTaskIntent,
    cancel_pending_tasks,
    insert_or_reuse_communication_task,
    validate_recipient_and_contact_point,
)
from request_engine.modules.communications.application.errors import CommunicationDedupeConflict
from request_engine.modules.communications.contracts.notification_programs import (
    OccurrenceRequest,
    ProgramStep,
)
from request_engine.modules.communications.domain.errors import ChannelPurposeDisabled
from request_engine.modules.communications.domain.notification_program import MAX_STEPS
from request_engine.modules.communications.domain.send_spreading import REMINDER_EARLY_SPREAD
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.default_timezone import PLATFORM_DEFAULT_TIMEZONE
from request_engine.platform.scheduling.store import schedule_action

__all__ = [
    "PostgresReservationLifecycleNotificationIntent",
    "appointment_display_words",
    "cancel_pending_tasks",
]

# Pending intents a later lifecycle fact can make stale. Appointment intents
# (confirmation, reminder, attendance request, call) are keyed by start time and kept
# only when the current snapshot still desires their exact dedupe key. A pending
# business-change notice (``reservation_changed``) is superseded only when the
# Reservation was really changed after it was written: cancelled, or moved off the slot
# the notice describes. A cancellation notice and a follow-up recall are never cancelled
# by the same Reservation's lifecycle.
SUPERSEDABLE_RESERVATION_PURPOSES = (
    "appointment_confirmation",
    "appointment_reminder",
    "attendance_confirmation_request",
    "attendance_confirmation_call",
    "reservation_changed",
)

_SCHEDULER = PostgresNotificationScheduler()


@dataclass(frozen=True, slots=True)
class _CurrentSlot:
    """The confirmed Reservation's slot now; a change notice describing it is current."""

    start_at: datetime
    end_at: datetime
    location_id: UUID | None


class PostgresReservationLifecycleNotificationIntent:
    """Materialize reservation communications after Booking has committed."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def reconcile_reservation_notifications(
        self,
        snapshot: ReservationLifecycleSnapshot,
        *,
        source_event_id: UUID,
    ) -> None:
        del source_event_id
        org = snapshot.organization_id
        async with tenant_transaction(self._session_factory, org) as session:
            db_now = cast(
                datetime,
                (await session.execute(text("SELECT clock_timestamp()"))).scalar_one(),
            )
            settings = await current_delivery_settings(session, org)
            steps = _program_steps(snapshot, settings.settings.attendance_call_after_minutes)
            live = _is_live(snapshot, db_now)
            confirmation = _confirmation_key(snapshot) if live else None
            keep = tuple(
                key
                for key in (
                    confirmation,
                    *(
                        step.dedupe_key
                        for step in steps
                        if live and db_now < _nominal(snapshot, step) < snapshot.start_at
                    ),
                )
                if key is not None
            )
            await _cancel_stale_pending_for_reservation(
                session,
                org,
                snapshot.reservation_id,
                keep_dedupe_keys=keep,
                current_subject=snapshot.subject_party_id,
                current_slot=(
                    _CurrentSlot(snapshot.start_at, snapshot.end_at, snapshot.location_id)
                    if snapshot.status == "confirmed"
                    else None
                ),
            )
            if not live:
                await _SCHEDULER.stop_occurrences(
                    session,
                    organization_id=org,
                    source_kind=RESERVATION_SOURCE_KIND,
                    source_id=snapshot.reservation_id,
                    reason="reservation_not_live",
                )
                return
            if confirmation is None and not steps:
                await _SCHEDULER.stop_occurrences(
                    session,
                    organization_id=org,
                    source_kind=RESERVATION_SOURCE_KIND,
                    source_id=snapshot.reservation_id,
                    reason="no_steps",
                )
                return
            await validate_recipient_and_contact_point(
                session,
                organization_id=org,
                recipient_party_id=snapshot.subject_party_id,
                contact_point_id=None,
            )
            if confirmation is not None and snapshot.notification_plan.confirmation:
                await _materialize_confirmation(session, snapshot, confirmation, db_now)
            if not steps:
                await _SCHEDULER.stop_occurrences(
                    session,
                    organization_id=org,
                    source_kind=RESERVATION_SOURCE_KIND,
                    source_id=snapshot.reservation_id,
                    reason="no_steps",
                )
                return
            await _SCHEDULER.open_occurrence(session, _occurrence(snapshot, steps))

    async def cancel_reservation_notifications(
        self,
        organization_id: UUID,
        reservation_id: UUID,
    ) -> None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            await _cancel_stale_pending_for_reservation(
                session,
                organization_id,
                reservation_id,
                keep_dedupe_keys=(),
                current_slot=None,
            )
            await _SCHEDULER.stop_occurrences(
                session,
                organization_id=organization_id,
                source_kind=RESERVATION_SOURCE_KIND,
                source_id=reservation_id,
                reason="reservation_cancelled",
            )


def appointment_display_words(snapshot: ReservationLifecycleSnapshot) -> dict[str, object]:
    """Service, professional, place and patient words of an appointment notice (null
    when unknown); shared by lifecycle intents and patient notices."""

    return {
        "service_name": snapshot.service_name,
        "resource_name": snapshot.resource_name,
        "location_name": snapshot.location_name,
        "location_address": snapshot.location_address,
        "patient_name": snapshot.patient_name,
    }


def _is_live(snapshot: ReservationLifecycleSnapshot, db_now: datetime) -> bool:
    raw_channels = snapshot.notification_plan.channel_policy.get("channels")
    return (
        snapshot.status == "confirmed"
        and snapshot.start_at > db_now
        and isinstance(raw_channels, list)
        and len(cast(list[object], raw_channels)) > 0
    )


def _render_context(snapshot: ReservationLifecycleSnapshot) -> dict[str, object]:
    return {
        "reservation_id": str(snapshot.reservation_id),
        "start_at": snapshot.start_at.isoformat(),
        "end_at": snapshot.end_at.isoformat(),
        "location_id": str(snapshot.location_id) if snapshot.location_id else None,
        # Local clock for organization quiet hours (Location, else organization default).
        "timezone": snapshot.timezone,
        # Booking origin (immutable Reservation facts): channels skips a WhatsApp
        # confirmation that would repeat the assistant's in-chat summary when the
        # destination is the very contact that booked (README, "Booking origin").
        "booked_via": snapshot.booked_via,
        "booked_by_contact": (
            {
                "channel": snapshot.booked_by_contact_channel,
                "value": snapshot.booked_by_contact_value,
            }
            if snapshot.booked_by_contact_channel is not None
            else None
        ),
        # Display words so channels can write like a receptionist (README, "Notice
        # words"). Frozen with the occurrence: a later rename keeps the words planned.
        **appointment_display_words(snapshot),
    }


def _subject_suffix(snapshot: ReservationLifecycleSnapshot) -> str:
    # After staff moved the appointment to another patient (``subject_changed_at``), the
    # intents are new ones for the new recipient: the old patient's keys were withdrawn.
    if snapshot.subject_changed_at is None:
        return ""
    return f":subject:{snapshot.subject_party_id}:{snapshot.subject_changed_at.isoformat()}"


def _key(snapshot: ReservationLifecycleSnapshot, kind: str) -> str:
    return (
        f"reservation:{snapshot.reservation_id}:{kind}:{snapshot.start_at.isoformat()}"
        f"{_subject_suffix(snapshot)}:v1"
    )


def _confirmation_key(snapshot: ReservationLifecycleSnapshot) -> str | None:
    return _key(snapshot, "confirmation") if snapshot.notification_plan.confirmation else None


def _before(minutes: int) -> tuple[int, int]:
    """(offset_days, offset_minutes) of an exact duration before the start."""
    days, rest = divmod(minutes, 24 * 60)
    return -days, -rest


def _nominal(snapshot: ReservationLifecycleSnapshot, step: ProgramStep) -> datetime:
    return snapshot.start_at + timedelta(days=step.offset_days, minutes=step.offset_minutes)


def _program_steps(
    snapshot: ReservationLifecycleSnapshot, call_after_minutes: int
) -> tuple[ProgramStep, ...]:
    """Reminders (largest first, at most ``MAX_STEPS - 2``), the attendance request and,
    when the call would still land before the start, the unanswered-attendance call."""

    plan = snapshot.notification_plan
    steps: list[ProgramStep] = []
    offsets = sorted({m for m in plan.reminders_before_minutes if m > 0}, reverse=True)
    for minutes in offsets[: MAX_STEPS - 2]:
        steps.append(
            ProgramStep(
                "appointment_reminder",
                *_before(minutes),
                early_spread=REMINDER_EARLY_SPREAD,
                render_extra={"minutes_before": minutes},
                dedupe_key=_key(snapshot, f"reminder:{minutes}"),
            )
        )
    request = plan.attendance_request_before_minutes
    if plan.attendance_confirmation_required and request is not None and request > 0:
        steps.append(
            ProgramStep(
                "attendance_confirmation_request",
                *_before(request),
                early_spread=REMINDER_EARLY_SPREAD,
                dedupe_key=_key(snapshot, "attendance-request"),
            )
        )
        if request - call_after_minutes > 0:
            steps.append(
                ProgramStep(
                    "attendance_confirmation_call",
                    *_before(request - call_after_minutes),
                    optional=True,
                    channel="voice",
                    unless_replied=True,
                    render_extra={"call_after_minutes": call_after_minutes},
                    dedupe_key=_key(snapshot, "attendance-call"),
                )
            )
    return tuple(steps)


def _occurrence(
    snapshot: ReservationLifecycleSnapshot, steps: tuple[ProgramStep, ...]
) -> OccurrenceRequest:
    return OccurrenceRequest(
        organization_id=snapshot.organization_id,
        program_key=REMINDERS_PROGRAM,
        source_kind=RESERVATION_SOURCE_KIND,
        source_id=snapshot.reservation_id,
        generation=appointment_generation(
            snapshot.start_at, snapshot.subject_party_id, snapshot.subject_changed_at
        ),
        anchor_at=snapshot.start_at,
        timezone=snapshot.timezone or PLATFORM_DEFAULT_TIMEZONE,
        recipient_party_id=snapshot.subject_party_id,
        steps=steps,
        task_source_kind="Reservation",
        task_dedupe_prefix="reservation-step",
        render_context=_render_context(snapshot),
        task_source_id=snapshot.reservation_id,
        task_not_before=True,
        channel_policy=snapshot.notification_plan.channel_policy,
    )


async def _materialize_confirmation(
    session: AsyncSession,
    snapshot: ReservationLifecycleSnapshot,
    dedupe_key: str,
    db_now: datetime,
) -> None:
    try:
        task, created = await insert_or_reuse_communication_task(
            session,
            CommunicationTaskIntent(
                organization_id=snapshot.organization_id,
                recipient_party_id=snapshot.subject_party_id,
                contact_point_id=None,
                purpose="appointment_confirmation",
                source_kind="Reservation",
                source_id=snapshot.reservation_id,
                channel_policy=snapshot.notification_plan.channel_policy,
                template_key="appointment_confirmation",
                template_version=1,
                render_context=_render_context(snapshot),
                dedupe_key=dedupe_key,
                not_before=None,
                expires_at=snapshot.start_at,
            ),
        )
    except CommunicationDedupeConflict:
        # A task for this deterministic key already exists with an earlier render shape:
        # it is the same intent.
        return
    except ChannelPurposeDisabled:
        # The organization switched this purpose off: create nothing new.
        return
    if not created:
        return
    await schedule_action(
        session,
        organization_id=snapshot.organization_id,
        owner_module="communications",
        action_type="dispatch_task",
        action_version=1,
        subject_kind="CommunicationTask",
        subject_id=task.id,
        dedupe_key=f"communications:dispatch:{task.id}:v1",
        execute_at=db_now,
        payload={"communication_task_id": str(task.id)},
        max_attempts=8,
    )


async def _cancel_stale_pending_for_reservation(
    session: AsyncSession,
    organization_id: UUID,
    reservation_id: UUID,
    *,
    keep_dedupe_keys: tuple[str, ...],
    current_slot: _CurrentSlot | None,
    current_subject: UUID | None = None,
) -> None:
    """Cancel pending Reservation intents the current state makes stale.

    ``current_slot`` is None when the Reservation is no longer confirmed: every pending
    supersedable intent goes. Otherwise a ``reservation_changed`` notice whose slot is
    still the Reservation's slot is kept whatever fact triggered this reconcile.
    """

    task_rows = (
        await session.execute(
            text(
                """
                SELECT id
                FROM request_engine.communication_tasks
                WHERE organization_id = :organization_id
                  AND source_kind = 'Reservation'
                  AND source_id = :reservation_id
                  AND status = 'pending'
                  AND purpose = ANY(CAST(:purposes AS text[]))
                  AND (
                      cardinality(CAST(:keep_dedupe_keys AS text[])) = 0
                      OR dedupe_key <> ALL(CAST(:keep_dedupe_keys AS text[]))
                      -- Addressed to a patient who is no longer the appointment's subject.
                      OR recipient_party_id IS DISTINCT FROM
                         COALESCE(CAST(:current_subject AS uuid), recipient_party_id)
                  )
                  AND (
                      recipient_party_id IS DISTINCT FROM
                         COALESCE(CAST(:current_subject AS uuid), recipient_party_id)
                      OR purpose <> 'reservation_changed'
                      OR CAST(:current_start_at AS timestamptz) IS NULL
                      OR CAST(render_context->>'start_at' AS timestamptz)
                         IS DISTINCT FROM CAST(:current_start_at AS timestamptz)
                      OR CAST(render_context->>'end_at' AS timestamptz)
                         IS DISTINCT FROM CAST(:current_end_at AS timestamptz)
                      OR render_context->>'location_id'
                         IS DISTINCT FROM CAST(:current_location_id AS text)
                  )
                ORDER BY id
                FOR UPDATE
                """
            ),
            {
                "organization_id": organization_id,
                "reservation_id": reservation_id,
                "keep_dedupe_keys": list(keep_dedupe_keys),
                "purposes": list(SUPERSEDABLE_RESERVATION_PURPOSES),
                "current_subject": current_subject,
                "current_start_at": current_slot.start_at if current_slot else None,
                "current_end_at": current_slot.end_at if current_slot else None,
                "current_location_id": (
                    str(current_slot.location_id)
                    if current_slot is not None and current_slot.location_id is not None
                    else None
                ),
            },
        )
    ).all()
    await cancel_pending_tasks(
        session, organization_id, tuple(cast(UUID, row[0]) for row in task_rows)
    )
