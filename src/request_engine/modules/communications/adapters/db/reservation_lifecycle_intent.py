from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.contracts.lifecycle import ReservationLifecycleSnapshot
from request_engine.modules.communications.adapters.db.task_store import (
    CommunicationTaskIntent,
    insert_or_reuse_communication_task,
    validate_recipient_and_contact_point,
)
from request_engine.modules.communications.application.errors import CommunicationDedupeConflict
from request_engine.modules.communications.contracts.tasks import CommunicationTask
from request_engine.modules.communications.domain.errors import ChannelPurposeDisabled
from request_engine.modules.communications.domain.send_spreading import (
    REMINDER_EARLY_SPREAD,
    spread_earlier,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.scheduling.store import schedule_action

# Pending intents a later lifecycle fact can make stale. Appointment intents
# (confirmation, reminder, attendance request) are keyed by start time and kept only when
# the current snapshot still desires their exact dedupe key. A pending business-change
# notice (``reservation_changed``: rescheduled or day_closed) is superseded only when the
# Reservation was really changed after it was written: cancelled, or moved off the slot
# the notice describes (render_context start_at / end_at / location_id). A retried or
# replayed older lifecycle fact re-runs this reconcile against the CURRENT snapshot and
# therefore never withdraws a notice that is still the latest truth. A cancellation notice
# and a follow-up recall are never cancelled by the same Reservation's lifecycle.
SUPERSEDABLE_RESERVATION_PURPOSES = (
    "appointment_confirmation",
    "appointment_reminder",
    "attendance_confirmation_request",
    "reservation_changed",
)


# Slot-boundary sends spread EARLIER (anti-ban, ``domain/send_spreading``): a reminder
# may arrive a few minutes early, never late.
EARLY_SPREAD_PURPOSES = frozenset({"appointment_reminder", "attendance_confirmation_request"})


@dataclass(frozen=True, slots=True)
class _CurrentSlot:
    """The confirmed Reservation's slot now; a change notice describing it is current."""

    start_at: datetime
    end_at: datetime
    location_id: UUID | None


@dataclass(frozen=True, slots=True)
class _DesiredCommunication:
    purpose: str
    template_key: str
    dedupe_key: str
    render_context: dict[str, object]
    not_before: datetime | None
    expires_at: datetime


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
        plan = snapshot.notification_plan
        async with tenant_transaction(self._session_factory, snapshot.organization_id) as session:
            db_now = cast(
                datetime,
                (await session.execute(text("SELECT clock_timestamp()"))).scalar_one(),
            )
            desired = _desired_communications(snapshot, db_now)
            await _cancel_stale_pending_for_reservation(
                session,
                snapshot.organization_id,
                snapshot.reservation_id,
                keep_dedupe_keys=tuple(item.dedupe_key for item in desired),
                current_subject=snapshot.subject_party_id,
                current_slot=(
                    _CurrentSlot(
                        start_at=snapshot.start_at,
                        end_at=snapshot.end_at,
                        location_id=snapshot.location_id,
                    )
                    if snapshot.status == "confirmed"
                    else None
                ),
            )
            if snapshot.status != "confirmed" or not desired:
                return
            raw_channels = plan.channel_policy.get("channels")
            if not isinstance(raw_channels, list) or not raw_channels:
                return
            await validate_recipient_and_contact_point(
                session,
                organization_id=snapshot.organization_id,
                recipient_party_id=snapshot.subject_party_id,
                contact_point_id=None,
            )
            for item in desired:
                await _materialize(
                    session,
                    snapshot=snapshot,
                    desired=item,
                    channel_policy=plan.channel_policy,
                    db_now=db_now,
                )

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


def _desired_communications(
    snapshot: ReservationLifecycleSnapshot,
    db_now: datetime,
) -> tuple[_DesiredCommunication, ...]:
    if snapshot.status != "confirmed" or snapshot.start_at <= db_now:
        return ()
    plan = snapshot.notification_plan
    raw_channels = plan.channel_policy.get("channels")
    if not isinstance(raw_channels, list) or not raw_channels:
        return ()
    context: dict[str, object] = {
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
        # words"). Frozen with the task: a later rename keeps the words already written.
        **appointment_display_words(snapshot),
    }
    # After staff moved the appointment to another patient (``subject_changed_at``), the
    # intents are new ones for the new recipient: the old patient's keys were withdrawn.
    subject = (
        f":subject:{snapshot.subject_party_id}:{snapshot.subject_changed_at.isoformat()}"
        if snapshot.subject_changed_at is not None
        else ""
    )
    result: list[_DesiredCommunication] = []
    if plan.confirmation:
        result.append(
            _DesiredCommunication(
                purpose="appointment_confirmation",
                template_key="appointment_confirmation",
                dedupe_key=(
                    f"reservation:{snapshot.reservation_id}:confirmation:"
                    f"{snapshot.start_at.isoformat()}{subject}:v1"
                ),
                render_context=context,
                not_before=None,
                expires_at=snapshot.start_at,
            )
        )
    for offset in plan.reminders_before_minutes:
        not_before = snapshot.start_at - timedelta(minutes=offset)
        if db_now < not_before < snapshot.start_at:
            result.append(
                _DesiredCommunication(
                    purpose="appointment_reminder",
                    template_key="appointment_reminder",
                    dedupe_key=(
                        f"reservation:{snapshot.reservation_id}:reminder:{offset}:"
                        f"{snapshot.start_at.isoformat()}{subject}:v1"
                    ),
                    render_context={**context, "minutes_before": offset},
                    not_before=not_before,
                    expires_at=snapshot.start_at,
                )
            )
    request_offset = plan.attendance_request_before_minutes
    if plan.attendance_confirmation_required and request_offset is not None:
        not_before = snapshot.start_at - timedelta(minutes=request_offset)
        if db_now < not_before < snapshot.start_at:
            result.append(
                _DesiredCommunication(
                    purpose="attendance_confirmation_request",
                    template_key="attendance_confirmation_request",
                    dedupe_key=(
                        f"reservation:{snapshot.reservation_id}:attendance-request:"
                        f"{snapshot.start_at.isoformat()}{subject}:v1"
                    ),
                    render_context=context,
                    not_before=not_before,
                    expires_at=snapshot.start_at,
                )
            )
    return tuple(result)


async def _materialize(
    session: AsyncSession,
    *,
    snapshot: ReservationLifecycleSnapshot,
    desired: _DesiredCommunication,
    channel_policy: dict[str, object],
    db_now: datetime,
) -> None:
    try:
        task, created = await _insert_or_reuse(
            session, snapshot=snapshot, desired=desired, channel_policy=channel_policy
        )
    except CommunicationDedupeConflict:
        # A task for this deterministic key already exists with an earlier render shape
        # (e.g. recorded before ``timezone`` joined the context): it is the same intent.
        return
    except ChannelPurposeDisabled:
        # The organization switched this purpose off: create nothing new. The desired
        # dedupe key stays in the keep-set, so a task created before the switch keeps
        # its frozen snapshot and still delivers (module README, channel policy).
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
        execute_at=_dispatch_at(desired, task.id, db_now),
        payload={"communication_task_id": str(task.id)},
        max_attempts=8,
    )


def _dispatch_at(desired: _DesiredCommunication, task_id: UUID, db_now: datetime) -> datetime:
    """Planned instant, moved EARLIER by the task's anti-ban offset for reminders and
    attendance requests (never later than planned, never before now); a booking
    confirmation is sent right away."""

    if desired.not_before is None:
        return db_now
    if desired.purpose in EARLY_SPREAD_PURPOSES:
        return spread_earlier(desired.not_before, task_id, REMINDER_EARLY_SPREAD, not_before=db_now)
    return desired.not_before


async def _insert_or_reuse(
    session: AsyncSession,
    *,
    snapshot: ReservationLifecycleSnapshot,
    desired: _DesiredCommunication,
    channel_policy: dict[str, object],
) -> tuple[CommunicationTask, bool]:
    return await insert_or_reuse_communication_task(
        session,
        CommunicationTaskIntent(
            organization_id=snapshot.organization_id,
            recipient_party_id=snapshot.subject_party_id,
            contact_point_id=None,
            purpose=desired.purpose,
            source_kind="Reservation",
            source_id=snapshot.reservation_id,
            channel_policy=channel_policy,
            template_key=desired.template_key,
            template_version=1,
            render_context=desired.render_context,
            dedupe_key=desired.dedupe_key,
            not_before=desired.not_before,
            expires_at=desired.expires_at,
        ),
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


async def cancel_pending_tasks(
    session: AsyncSession, organization_id: UUID, task_ids: tuple[UUID, ...]
) -> None:
    """Cancel already locked pending tasks and their pending dispatch actions."""

    if not task_ids:
        return
    await session.execute(
        text(
            """
            UPDATE request_engine.communication_tasks
            SET status = 'cancelled', revision = revision + 1,
                updated_at = clock_timestamp()
            WHERE organization_id = :organization_id
              AND id = ANY(CAST(:task_ids AS uuid[]))
              AND status = 'pending'
            """
        ),
        {"organization_id": organization_id, "task_ids": [str(value) for value in task_ids]},
    )
    await session.execute(
        text(
            """
            UPDATE request_engine.scheduled_actions
            SET status = 'cancelled', updated_at = clock_timestamp()
            WHERE organization_id = :organization_id
              AND owner_module = 'communications'
              AND subject_kind = 'CommunicationTask'
              AND subject_id = ANY(CAST(:task_ids AS uuid[]))
              AND status = 'pending'
            """
        ),
        {"organization_id": organization_id, "task_ids": [str(value) for value in task_ids]},
    )
