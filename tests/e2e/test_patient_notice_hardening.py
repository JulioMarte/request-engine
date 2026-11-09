"""Patient-notice hardening on PostgreSQL 18 (follow-up to 0015).

Protected guarantees: INV-PATIENT-NOTICE-001, INV-OUTBOX-001, INV-WORKER-001.

Plausible defects that must turn this red:

* an organization that switched an appointment purpose (confirmation, reminder,
  slot offer) off making the lifecycle/release worker raise, so the Outbox fact is never
  completed nor published, or a task being created for the disabled purpose anyway, or a
  task created before the switch being cancelled by a replay;
* a malformed booking policy on a check-in fact failing that fact (not published);
* a follow-up recall that a later appointment withdrew or suppressed NOT coming back
  when that appointment is cancelled or recorded as a no-show, coming back twice on
  replay, or a stale recall being sent although a return visit was booked after the
  recall was planned;
* a patient with several appointments covered by one closed day receiving one notice
  per appointment;
* a retried/replayed older reservation.created.v1 or reservation.rescheduled.v1 fact
  cancelling a pending day_closed or rescheduled notice that is still the latest truth,
  or withdrawing the recall of a later visit (only a real return visit may);
* a retried/replayed reservation.created.v1 processed after start + no_show_after_minutes
  failing the Outbox fact (ScheduledActionDedupeConflict) or moving, duplicating or
  reviving the Reservation's no-show ScheduledAction (pending, leased or completed), or
  such a replay of a no-show appointment withdrawing the recall its no-show restored.

Execution boundary: business commands through the real ASGI app and owner command
adapters on the least-privilege application login; every Outbox fact goes through the
real ``OutboxPipelineProcessor`` (internal handlers, then publisher) with the same
composition as the production worker, and dispatch through the real
``prepare_dispatch`` with the production Booking guard. The admin connection seeds the
tenant, past visits, booking policies (including a deliberately malformed one standing
for corrupted legacy data the command layer would refuse) and channel policy rows, and
reads authoritative rows as the oracle.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from request_engine.entrypoints.worker.outbox_runtime import (
    OutboxEvent,
    OutboxPipelineProcessor,
    ReservationLifecycleOutboxHandler,
)
from request_engine.entrypoints.worker.patient_notice_events import PatientNoticeOutboxHandler
from request_engine.entrypoints.worker.reservation_lifecycle import PatientNoticeComposition
from request_engine.modules.booking.adapters.db.attendance_commands import (
    PostgresAttendanceCommands,
)
from request_engine.modules.booking.adapters.db.capacity_error_boundary import (
    CapacitySafeSlotOfferCapacity,
)
from request_engine.modules.booking.adapters.db.lifecycle_reader import (
    PostgresReservationLifecycleReader,
)
from request_engine.modules.booking.adapters.db.lifecycle_scheduling import (
    PostgresReservationLifecycleScheduling,
)
from request_engine.modules.booking.adapters.db.notice_reader import (
    PostgresFollowUpRecallGuard,
    PostgresReservationNoticeReader,
)
from request_engine.modules.booking.adapters.worker.no_show import NoShowScheduledHandler
from request_engine.modules.booking.application.commands.check_in_reservation import (
    CheckInReservationCommand,
    check_in_reservation,
)
from request_engine.modules.booking.application.commands.evaluate_no_show import (
    EvaluateNoShowCommand,
)
from request_engine.modules.catalog.adapters.db.operational_profile_commands import (
    PostgresOperationalProfileCommands,
)
from request_engine.modules.catalog.application.commands.set_location_hours_exception import (
    SetLocationHoursExceptionCommand,
)
from request_engine.modules.communications.adapters.db.delivery_store import (
    DeliveryWorkKind,
    prepare_dispatch,
)
from request_engine.modules.communications.adapters.db.patient_notice_intent import (
    PostgresPatientNoticeIntent,
)
from request_engine.modules.communications.adapters.db.reservation_lifecycle_intent import (
    PostgresReservationLifecycleNotificationIntent,
)
from request_engine.modules.communications.adapters.db.slot_offer_intent import (
    PostgresSlotOfferNotificationIntent,
)
from request_engine.modules.queue.adapters.db.released_slot_recovery import (
    PostgresReleasedSlotRecovery,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.outbox.worker import OutboxLease
from request_engine.platform.scheduling.postgres import (
    PostgresScheduledActionWorker,
    ScheduledActionLease,
)

from .operational_support import PgConnection
from .tenant_sandbox import client_with_actors, seed_tenant_sandbox
from .test_patient_notices_http import (
    ANA,
    DAY,
    JUAN,
    World,
    appointment_slots,
    book_appointment,
    cancel_appointment,
    reschedule_appointment,
)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
]


class RecordingPublisher:
    def __init__(self) -> None:
        self.published: list[UUID] = []

    async def publish(self, event: OutboxEvent) -> None:
        self.published.append(event.id)


class PipelineWorld(World):
    """World whose drain goes through the production Outbox pipeline (handlers, publish)."""

    def __init__(self, conn: PgConnection, prefix: str) -> None:
        super().__init__(conn, seed_tenant_sandbox(conn, prefix))
        self.publisher = RecordingPublisher()

    def set_policy(self, policy: dict[str, object], revision: int) -> None:
        self.conn.execute(
            "INSERT INTO request_engine.offering_version_booking_policies (organization_id, "
            "offering_version_id, revision, booking_policy) VALUES (%s, %s, %s, %s::jsonb)",
            (
                self.sandbox.organization_id,
                self.sandbox.offering_version_id,
                revision,
                json.dumps(policy),
            ),
        )

    def disable(self, purpose: str) -> None:
        self.conn.execute(
            "INSERT INTO request_engine.organization_channel_policies (organization_id, "
            "purpose, enabled, channel_policy, revision) VALUES (%s, %s, false, "
            '\'{"channels": ["whatsapp"]}\'::jsonb, 1)',
            (self.sandbox.organization_id, purpose),
        )

    def seeded_visit(self, subject: UUID, hours_ago: int, policy: dict[str, object]) -> UUID:
        start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=hours_ago)
        return self.seeded_visit_at(subject, start, policy)

    def seeded_visit_at(self, subject: UUID, start: datetime, policy: dict[str, object]) -> UUID:
        end = start + timedelta(minutes=30)
        with self.conn.transaction():
            reservation_id = self.id(
                "INSERT INTO request_engine.reservations (organization_id, offering_version_id, "
                "subject_party_id, location_id, during, booking_policy_snapshot) VALUES "
                "(%s, %s, %s, %s, tstzrange(%s, %s, '[)'), %s::jsonb) RETURNING id",
                (
                    self.sandbox.organization_id,
                    self.sandbox.offering_version_id,
                    subject,
                    self.sandbox.location_id,
                    start,
                    end,
                    json.dumps(policy),
                ),
            )
            self.conn.execute(
                "INSERT INTO request_engine.capacity_claims (organization_id, resource_id, "
                "requirement_id, reservation_id, during, quantity) VALUES "
                "(%s, %s, %s, %s, tstzrange(%s, %s, '[)'), 1)",
                (
                    self.sandbox.organization_id,
                    self.sandbox.resource_id,
                    self.sandbox.requirement_id,
                    reservation_id,
                    start,
                    end,
                ),
            )
        return reservation_id

    async def drain(self, sessions: SessionFactory) -> int:
        composition = PatientNoticeComposition(
            reader=PostgresReservationNoticeReader(sessions),
            notices=PostgresPatientNoticeIntent(
                sessions, follow_up_guard=PostgresFollowUpRecallGuard()
            ),
        )
        processor = OutboxPipelineProcessor(
            publisher=self.publisher,
            internal_handlers=PatientNoticeOutboxHandler(composition).handlers(),
            fenced_internal_handlers=ReservationLifecycleOutboxHandler(
                worker_principal_id=self.agent_id,
                reader=PostgresReservationLifecycleReader(sessions),
                scheduling=PostgresReservationLifecycleScheduling(sessions),
                notifications=PostgresReservationLifecycleNotificationIntent(sessions),
                recovery=PostgresReleasedSlotRecovery(
                    sessions,
                    capacity=CapacitySafeSlotOfferCapacity(),
                    notification=PostgresSlotOfferNotificationIntent(),
                ),
                patient_notices=composition,
            ).handlers(),
        )
        rows = self.conn.execute(
            "SELECT id, event_type, schema_version, aggregate_kind, aggregate_id, payload "
            "FROM request_engine.outbox_messages WHERE organization_id = %s ORDER BY id",
            (self.sandbox.organization_id,),
        ).fetchall()
        handled = 0
        for row in rows:
            event_id = cast(UUID, row[0])
            if event_id in self.processed:
                continue
            self.processed.add(event_id)
            # Any exception here is exactly what fails the Outbox message in production.
            await processor.process(
                OutboxLease(
                    id=event_id,
                    organization_id=self.sandbox.organization_id,
                    claim_token=uuid4(),
                    event_type=cast(str, row[1]),
                    schema_version=cast(int, row[2]),
                    aggregate_kind=cast(str | None, row[3]),
                    aggregate_id=cast(UUID | None, row[4]),
                    payload=cast(dict[str, object], row[5]),
                    attempt_count=1,
                    lease_until=datetime.now(UTC) + timedelta(minutes=5),
                )
            )
            handled += 1
        return handled

    def recalls(self, visit: UUID) -> list[dict[str, Any]]:
        return self.tasks(visit, "follow_up_due")

    async def redeliver(self, sessions: SessionFactory, event_ids: list[UUID]) -> None:
        """Hand already-processed Outbox facts to the worker again (retry/replay)."""
        assert event_ids and set(event_ids) <= self.processed
        self.processed.difference_update(event_ids)
        assert await self.drain(sessions) == len(event_ids)

    def outbox_ids(self, event_type: str) -> list[UUID]:
        return [
            cast(UUID, row[0])
            for row in self.conn.execute(
                "SELECT id FROM request_engine.outbox_messages "
                "WHERE organization_id = %s AND event_type = %s ORDER BY id",
                (self.sandbox.organization_id, event_type),
            ).fetchall()
        ]

    async def check_in(self, sessions: SessionFactory, reservation_id: UUID) -> None:
        await check_in_reservation(
            PostgresAttendanceCommands(sessions),
            CheckInReservationCommand(
                organization_id=self.sandbox.organization_id,
                principal_id=self.agent_id,
                reservation_id=reservation_id,
                source_key="test:desk",
                idempotency_key=f"checkin-{uuid4().hex}",
                expected_revision=1,
                allow_subject_override=True,
            ),
        )

    def append_created_fact(self, reservation_id: UUID) -> None:
        """The reservation.created.v1 fact with the payload Booking appends
        (contextual_reservation_commands); seeded because a past slot cannot be booked."""
        row = self.conn.execute(
            "SELECT subject_party_id, lower(during), upper(during) "
            "FROM request_engine.reservations WHERE id = %s",
            (reservation_id,),
        ).fetchone()
        assert row is not None
        fact = {
            "reservation_id": str(reservation_id),
            "offering_version_id": str(self.sandbox.offering_version_id),
            "subject_party_id": str(row[0]),
            "location_id": str(self.sandbox.location_id),
            "start_at": row[1].isoformat(),
            "end_at": row[2].isoformat(),
        }
        self.conn.execute(
            "INSERT INTO request_engine.outbox_messages (organization_id, event_type, "
            "aggregate_kind, aggregate_id, payload) VALUES (%s, 'reservation.created.v1', "
            "'Reservation', %s, %s::jsonb)",
            (self.sandbox.organization_id, reservation_id, json.dumps(fact)),
        )

    def no_show_actions(self, reservation_id: UUID) -> list[tuple[Any, ...]]:
        """Every Booking no-show ScheduledAction of the Reservation, whole durable state."""
        return [
            tuple(row)
            for row in self.conn.execute(
                "SELECT id, dedupe_key, execute_at, next_attempt_at, status, attempt_count, "
                "claim_token, lease_until, completed_at, payload, updated_at "
                "FROM request_engine.scheduled_actions WHERE organization_id = %s "
                "AND owner_module = 'booking' AND action_type = 'evaluate_no_show' "
                "AND subject_id = %s ORDER BY created_at, id",
                (self.sandbox.organization_id, reservation_id),
            ).fetchall()
        ]

    async def claim_action(
        self, scheduler: PostgresScheduledActionWorker, action_id: UUID
    ) -> ScheduledActionLease:
        """Claim through the production cross-tenant claim surface and keep only this
        test's action; due work left behind by earlier tests is handed straight back."""
        leases = await scheduler.claim(limit=500)
        for other in leases:
            if other.id != action_id:
                await scheduler.retry_after(
                    other, delay=timedelta(0), error_class="e2e_claimed_elsewhere"
                )
        mine = [lease for lease in leases if lease.id == action_id]
        assert len(mine) == 1
        return mine[0]

    def checked_in_at(self, reservation_id: UUID) -> datetime:
        row = self.conn.execute(
            "SELECT checked_in_at FROM request_engine.reservation_attendance "
            "WHERE reservation_id = %s",
            (reservation_id,),
        ).fetchone()
        assert row is not None and row[0] is not None
        return cast(datetime, row[0])


FOLLOW_UP_POLICY: dict[str, object] = {
    "slot_step_minutes": 30,
    "communications": {"follow_up_after_days": 180},
}


@pytest.mark.asyncio
async def test_disabled_appointment_purposes_create_nothing_and_never_fail_the_worker(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = PipelineWorld(e2e_admin_conn, "disabled")
    world.set_policy(
        {
            "slot_step_minutes": 30,
            "communications": {
                "confirmation": True,
                "reminders_before_minutes": [60],
                "channel_policy": {"channels": ["whatsapp"]},
            },
            "slot_recovery": {"enabled": True, "minimum_lead_minutes": 30},
        },
        revision=1,
    )
    world.disable("appointment_confirmation")
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, world.sandbox)
        juan = await book_appointment(client, slots[0], world.juan, "agent", JUAN)
        # Before the fix this raised ChannelPurposeDisabled inside the lifecycle reconcile:
        # reservation.created.v1 was never completed nor published.
        await world.drain(e2e_session_factory)
        created_ids = world.outbox_ids("reservation.created.v1")
        assert created_ids and set(created_ids) <= set(world.publisher.published)
        assert world.tasks(juan["id"], "appointment_confirmation") == []
        reminders = world.tasks(juan["id"], "appointment_reminder")
        assert [t["status"] for t in reminders] == ["pending"]
        # Local clock for quiet hours (Location timezone) travels with lifecycle tasks.
        assert reminders[0]["render_context"]["timezone"] == "America/Santo_Domingo"

        # Reminders switched off later: the reminder created before keeps its frozen
        # snapshot and survives a replay of every fact (in-flight tasks keep delivering).
        world.disable("appointment_reminder")
        await world.replay_all(e2e_session_factory)
        assert [t["status"] for t in world.tasks(juan["id"], "appointment_reminder")] == ["pending"]

        # A reschedule makes that reminder stale (cancelled) and creates no new one.
        juan = await reschedule_appointment(client, juan, slots[2], "staff", None)
        await world.drain(e2e_session_factory)
        assert [t["status"] for t in world.tasks(juan["id"], "appointment_reminder")] == [
            "cancelled"
        ]
        assert world.tasks(juan["id"], "appointment_confirmation") == []

        # Slot offers switched off while a waitlist candidate exists: the release worker
        # opens the opportunity but issues no offer/hold instead of raising.
        e2e_admin_conn.execute(
            "INSERT INTO request_engine.waitlist_entries (organization_id, offering_id, "
            "subject_party_id, location_id) VALUES (%s, %s, %s, %s)",
            (
                world.sandbox.organization_id,
                world.sandbox.offering_id,
                world.ana,
                world.sandbox.location_id,
            ),
        )
        world.disable("slot_offer_available")
        await cancel_appointment(client, juan, "staff", None)
        await world.drain(e2e_session_factory)
        cancelled_ids = world.outbox_ids("reservation.cancelled.v1")
        assert cancelled_ids and set(cancelled_ids) <= set(world.publisher.published)
    counts = e2e_admin_conn.execute(
        "SELECT (SELECT count(*) FROM request_engine.slot_opportunities "
        "        WHERE organization_id = %s AND status = 'open'), "
        "       (SELECT count(*) FROM request_engine.slot_offers WHERE organization_id = %s), "
        "       (SELECT count(*) FROM request_engine.communication_tasks "
        "        WHERE organization_id = %s AND purpose = 'slot_offer_available')",
        (world.sandbox.organization_id,) * 3,
    ).fetchone()
    # Two released slots (the reschedule and the cancellation), both left open.
    assert counts == (2, 0, 0)


@pytest.mark.asyncio
async def test_malformed_follow_up_policy_skips_recall_but_fact_is_published(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = PipelineWorld(e2e_admin_conn, "badpolicy")
    # Corrupted legacy row standing for data the catalog command would refuse.
    world.set_policy(
        {"slot_step_minutes": 30, "communications": {"follow_up_after_days": "soon"}},
        revision=1,
    )
    visit = world.seeded_visit(world.juan, 1, {"slot_step_minutes": 30})
    await world.check_in(e2e_session_factory, visit)
    await world.drain(e2e_session_factory)
    checked_in = world.outbox_ids("reservation.checked_in.v1")
    assert checked_in and set(checked_in) <= set(world.publisher.published)
    assert world.recalls(visit) == []

    # Once the owner fixes the rule, the next attended visit schedules normally.
    world.set_policy(FOLLOW_UP_POLICY, revision=2)
    second = world.seeded_visit(world.ana, 2, {"slot_step_minutes": 30})
    await world.check_in(e2e_session_factory, second)
    await world.drain(e2e_session_factory)
    assert [t["status"] for t in world.recalls(second)] == ["pending"]


@pytest.mark.asyncio
async def test_withdrawn_recall_returns_when_the_return_visit_is_cancelled(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = PipelineWorld(e2e_admin_conn, "restore")
    world.set_policy(FOLLOW_UP_POLICY, revision=1)
    visit = world.seeded_visit(world.juan, 1, {"slot_step_minutes": 30})
    await world.check_in(e2e_session_factory, visit)
    await world.drain(e2e_session_factory)
    due_at = world.checked_in_at(visit) + timedelta(days=180)
    assert [t["status"] for t in world.recalls(visit)] == ["pending"]

    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, world.sandbox)
        first_return = await book_appointment(client, slots[0], world.juan, "agent", JUAN)
        await world.drain(e2e_session_factory)
        assert [t["status"] for t in world.recalls(visit)] == ["cancelled"]

        # Juan cancels the return visit himself: the recall comes back, same due date.
        await cancel_appointment(client, first_return, "agent", JUAN)
        await world.drain(e2e_session_factory)
        recalls = world.recalls(visit)
        assert [t["status"] for t in recalls] == ["cancelled", "pending"]
        restored = recalls[1]
        assert restored["dedupe_key"] == (
            f"reservation:{visit}:follow-up:restored:{first_return['id']}:v1"
        )
        assert restored["not_before"] == due_at
        assert restored["render_context"]["restored"] is True
        assert restored["recipient_party_id"] == world.juan
        dispatch = e2e_admin_conn.execute(
            "SELECT execute_at FROM request_engine.scheduled_actions "
            "WHERE organization_id = %s AND subject_kind = 'CommunicationTask' "
            "AND action_type = 'dispatch_task' AND status = 'pending' AND subject_id = ("
            "  SELECT id FROM request_engine.communication_tasks "
            "  WHERE organization_id = %s AND dedupe_key = %s)",
            (world.sandbox.organization_id, world.sandbox.organization_id, restored["dedupe_key"]),
        ).fetchone()
        # Due date plus the recall's anti-ban offset (INV-SEND-SPREAD-001: 0-60 min).
        assert dispatch is not None
        assert due_at <= dispatch[0] <= due_at + timedelta(minutes=60)

        # Replaying every fact restores nothing twice.
        await world.replay_all(e2e_session_factory)
        assert [t["status"] for t in world.recalls(visit)] == ["cancelled", "pending"]

        # A second return visit withdraws the restored recall; cancelling THAT one brings
        # back exactly one new generation.
        second_return = await book_appointment(client, slots[1], world.juan, "agent", JUAN)
        await world.drain(e2e_session_factory)
        assert [t["status"] for t in world.recalls(visit)] == ["cancelled", "cancelled"]
        await cancel_appointment(client, second_return, "staff", None)
        await world.drain(e2e_session_factory)
        assert [t["status"] for t in world.recalls(visit)] == [
            "cancelled",
            "cancelled",
            "pending",
        ]
        # Ana (another patient) cancelling her appointment restores nothing for Juan.
        ana = await book_appointment(client, slots[3], world.ana, "agent", ANA)
        await cancel_appointment(client, ana, "agent", ANA)
        await world.drain(e2e_session_factory)
        assert len(world.recalls(visit)) == 3


@pytest.mark.asyncio
async def test_suppressed_recall_returns_after_no_show_of_the_later_visit(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = PipelineWorld(e2e_admin_conn, "noshow")
    world.set_policy(FOLLOW_UP_POLICY, revision=1)
    visit = world.seeded_visit(world.juan, 3, {"slot_step_minutes": 30})
    # A later appointment of the same service (one hour ago) that Juan did not attend.
    later = world.seeded_visit(
        world.juan,
        1,
        {"slot_step_minutes": 30, "attendance": {"no_show_after_minutes": 15}},
    )
    await world.check_in(e2e_session_factory, visit)
    await world.drain(e2e_session_factory)
    assert world.recalls(visit) == []  # suppressed: a later appointment exists

    await PostgresAttendanceCommands(e2e_session_factory).evaluate_no_show(
        EvaluateNoShowCommand(
            organization_id=world.sandbox.organization_id,
            principal_id=world.agent_id,
            reservation_id=later,
            idempotency_key=f"noshow-{uuid4().hex}",
        )
    )
    await world.drain(e2e_session_factory)
    no_show_ids = world.outbox_ids("reservation.no_show_recorded.v1")
    assert no_show_ids and set(no_show_ids) <= set(world.publisher.published)
    recalls = world.recalls(visit)
    assert [(t["status"], t["dedupe_key"]) for t in recalls] == [
        ("pending", f"reservation:{visit}:follow-up:restored:{later}:v1")
    ]
    assert recalls[0]["not_before"] == world.checked_in_at(visit) + timedelta(days=180)
    await world.replay_all(e2e_session_factory)
    assert len(world.recalls(visit)) == 1


@pytest.mark.asyncio
async def test_dispatch_cancels_a_recall_made_stale_by_a_racing_booking(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = PipelineWorld(e2e_admin_conn, "race")
    world.set_policy(FOLLOW_UP_POLICY, revision=1)
    visit = world.seeded_visit(world.juan, 1, {"slot_step_minutes": 30})
    await world.check_in(e2e_session_factory, visit)
    await world.drain(e2e_session_factory)
    recall_row = e2e_admin_conn.execute(
        "SELECT id FROM request_engine.communication_tasks "
        "WHERE organization_id = %s AND source_id = %s AND purpose = 'follow_up_due'",
        (world.sandbox.organization_id, visit),
    ).fetchone()
    assert recall_row is not None
    recall_id = cast(UUID, recall_row[0])
    guard = PostgresFollowUpRecallGuard()

    async def prepare() -> Any:
        async with tenant_transaction(
            e2e_session_factory, world.sandbox.organization_id
        ) as session:
            return await prepare_dispatch(
                session,
                organization_id=world.sandbox.organization_id,
                communication_task_id=recall_id,
                configured_provider_keys=("provider-a",),
                follow_up_guard=guard,
            )

    # No return visit: the guard lets dispatch proceed (it is not a blanket skip).
    first = await prepare()
    assert first.skip_reason != "follow_up_superseded"
    # Undo the first prepare's side effects so the task is a fresh pending recall again.
    e2e_admin_conn.execute(
        "DELETE FROM request_engine.communication_deliveries WHERE communication_task_id = %s",
        (recall_id,),
    )
    e2e_admin_conn.execute(
        "UPDATE request_engine.communication_tasks SET status = 'pending', "
        "contact_point_id = NULL WHERE id = %s",
        (recall_id,),
    )

    # A return visit committed whose lifecycle fact was not processed yet (the window
    # between the follow-up read and its commit): withdrawal never ran.
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, world.sandbox)
        await book_appointment(client, slots[0], world.juan, "agent", JUAN)
    assert [t["status"] for t in world.recalls(visit)] == ["pending"]

    work = await prepare()
    assert work.kind is DeliveryWorkKind.SKIP
    assert work.skip_reason == "follow_up_superseded"
    assert [t["status"] for t in world.recalls(visit)] == ["cancelled"]
    pending_actions = e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.scheduled_actions WHERE subject_id = %s "
        "AND status = 'pending'",
        (recall_id,),
    ).fetchone()
    assert pending_actions == (0,)
    deliveries = e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.communication_deliveries "
        "WHERE communication_task_id = %s",
        (recall_id,),
    ).fetchone()
    assert deliveries == (0,)


@pytest.mark.asyncio
async def test_closed_day_sends_one_notice_per_patient_with_affected_count(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = PipelineWorld(e2e_admin_conn, "fatigue")
    sandbox = world.sandbox
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, sandbox)
        juan_late = await book_appointment(client, slots[3], world.juan, "agent", JUAN)
        juan_early = await book_appointment(client, slots[0], world.juan, "agent", JUAN)
        ana = await book_appointment(client, slots[4], world.ana, "agent", ANA)
    await world.drain(e2e_session_factory)

    revision = e2e_admin_conn.execute(
        "SELECT operational_revision FROM request_engine.locations WHERE id = %s",
        (sandbox.location_id,),
    ).fetchone()
    assert revision is not None
    await PostgresOperationalProfileCommands(e2e_session_factory).set_location_hours_exception(
        SetLocationHoursExceptionCommand(
            organization_id=sandbox.organization_id,
            principal_id=world.agent_id,
            authority_party_id=sandbox.party_id,
            location_id=sandbox.location_id,
            start_at=DAY - timedelta(hours=13),
            end_at=DAY + timedelta(hours=11),
            exception_kind="unavailable",
            expected_operational_revision=cast(int, revision[0]),
            idempotency_key=f"closed-{uuid4().hex}",
            reason="Feriado",
        )
    )
    await world.drain(e2e_session_factory)
    closed_ids = world.outbox_ids("catalog.location_closed.v1")
    assert closed_ids and set(closed_ids) <= set(world.publisher.published)

    juan_notices = e2e_admin_conn.execute(
        "SELECT source_id, render_context FROM request_engine.communication_tasks "
        "WHERE organization_id = %s AND purpose = 'reservation_changed' "
        "AND recipient_party_id = %s",
        (sandbox.organization_id, world.juan),
    ).fetchall()
    assert len(juan_notices) == 1
    source_id, context = juan_notices[0]
    assert source_id == UUID(juan_early["id"])  # the earliest one is the anchor
    assert context["reservation_id"] == juan_early["id"]
    assert context["affected_count"] == 2
    assert context["affected_reservation_ids"] == [juan_early["id"], juan_late["id"]]
    assert datetime.fromisoformat(context["start_at"]) == datetime.fromisoformat(
        juan_early["start_at"]
    )
    ana_notices = world.tasks(ana["id"], "reservation_changed")
    assert len(ana_notices) == 1
    assert ana_notices[0]["render_context"]["affected_count"] == 1

    await world.replay_all(e2e_session_factory)
    total = e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.communication_tasks "
        "WHERE organization_id = %s AND purpose = 'reservation_changed'",
        (sandbox.organization_id,),
    ).fetchone()
    assert total == (2,)


async def close_location_day(world: PipelineWorld, sessions: SessionFactory) -> None:
    sandbox = world.sandbox
    revision = world.conn.execute(
        "SELECT operational_revision FROM request_engine.locations WHERE id = %s",
        (sandbox.location_id,),
    ).fetchone()
    assert revision is not None
    await PostgresOperationalProfileCommands(sessions).set_location_hours_exception(
        SetLocationHoursExceptionCommand(
            organization_id=sandbox.organization_id,
            principal_id=world.agent_id,
            authority_party_id=sandbox.party_id,
            location_id=sandbox.location_id,
            start_at=DAY - timedelta(hours=13),
            end_at=DAY + timedelta(hours=11),
            exception_kind="unavailable",
            expected_operational_revision=cast(int, revision[0]),
            idempotency_key=f"closed-{uuid4().hex}",
            reason="Feriado",
        )
    )


@pytest.mark.asyncio
async def test_replayed_booking_fact_never_withdraws_a_pending_day_closed_notice(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """A retry/replay of the older reservation.created.v1 fact re-runs the lifecycle
    reconcile; the closed-day notice is still the latest truth and must stay pending."""

    world = PipelineWorld(e2e_admin_conn, "dayreplay")
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, world.sandbox)
        juan = await book_appointment(client, slots[0], world.juan, "agent", JUAN)
    await world.drain(e2e_session_factory)
    created_ids = world.outbox_ids("reservation.created.v1")
    assert len(created_ids) == 1

    await close_location_day(world, e2e_session_factory)
    await world.drain(e2e_session_factory)
    notices = world.tasks(juan["id"], "reservation_changed")
    assert [(t["status"], t["template_key"]) for t in notices] == [
        ("pending", "reservation_changed.day_closed")
    ]

    # The older booking fact is delivered to the worker again.
    await world.redeliver(e2e_session_factory, created_ids)
    notices = world.tasks(juan["id"], "reservation_changed")
    assert [(t["status"], t["template_key"]) for t in notices] == [
        ("pending", "reservation_changed.day_closed")
    ]
    pending_dispatch = e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.scheduled_actions sa "
        "JOIN request_engine.communication_tasks t ON t.id = sa.subject_id "
        "WHERE t.organization_id = %s AND t.source_id = %s "
        "AND t.purpose = 'reservation_changed' AND sa.action_type = 'dispatch_task' "
        "AND sa.status = 'pending'",
        (world.sandbox.organization_id, UUID(juan["id"])),
    ).fetchone()
    assert pending_dispatch == (1,)

    # Replaying every fact (booking and closure) still keeps exactly that one notice live.
    await world.replay_all(e2e_session_factory)
    assert [t["status"] for t in world.tasks(juan["id"], "reservation_changed")] == ["pending"]


@pytest.mark.asyncio
async def test_replayed_lifecycle_facts_keep_the_latest_business_reschedule_notice(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """Replaying the booking or the reschedule fact keeps the pending rescheduled notice;
    only a genuinely later move of the appointment supersedes it."""

    world = PipelineWorld(e2e_admin_conn, "movereplay")
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, world.sandbox)
        juan = await book_appointment(client, slots[0], world.juan, "agent", JUAN)
        await world.drain(e2e_session_factory)
        juan = await reschedule_appointment(client, juan, slots[2], "staff", None)
        await world.drain(e2e_session_factory)
        first_notice = [
            (t["status"], t["template_key"]) for t in world.tasks(juan["id"], "reservation_changed")
        ]
        assert first_notice == [("pending", "reservation_changed.rescheduled")]

        await world.redeliver(e2e_session_factory, world.outbox_ids("reservation.created.v1"))
        assert [t["status"] for t in world.tasks(juan["id"], "reservation_changed")] == ["pending"]
        await world.redeliver(e2e_session_factory, world.outbox_ids("reservation.rescheduled.v1"))
        assert [t["status"] for t in world.tasks(juan["id"], "reservation_changed")] == ["pending"]

        # A later business move supersedes the first notice and issues a new one.
        juan = await reschedule_appointment(client, juan, slots[1], "staff", None)
        await world.drain(e2e_session_factory)
        changed = world.tasks(juan["id"], "reservation_changed")
        assert [t["status"] for t in changed] == ["cancelled", "pending"]
        assert datetime.fromisoformat(changed[1]["render_context"]["start_at"]) == (
            datetime.fromisoformat(juan["start_at"])
        )

        # Replaying every fact afterwards keeps that latest notice and nothing else.
        await world.replay_all(e2e_session_factory)
        assert [t["status"] for t in world.tasks(juan["id"], "reservation_changed")] == [
            "cancelled",
            "pending",
        ]


@pytest.mark.asyncio
async def test_replayed_booking_fact_of_an_earlier_visit_keeps_the_later_visit_recall(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """Redelivering the booking fact of an EARLIER appointment of the same service must
    not withdraw the recall of a later attended visit: the earlier appointment is not a
    return visit (Booking's shared definition: later, confirmed, not a no-show)."""

    world = PipelineWorld(e2e_admin_conn, "recallreplay")
    world.set_policy(FOLLOW_UP_POLICY, revision=1)
    earlier = world.seeded_visit(world.juan, 3, {"slot_step_minutes": 30})
    visit = world.seeded_visit(world.juan, 1, {"slot_step_minutes": 30})
    # The booking fact of the earlier appointment, with the payload Booking appends
    # (contextual_reservation_commands); seeded because a past slot cannot be booked.
    earlier_row = e2e_admin_conn.execute(
        "SELECT lower(during), upper(during) FROM request_engine.reservations WHERE id = %s",
        (earlier,),
    ).fetchone()
    assert earlier_row is not None
    created_fact = {
        "reservation_id": str(earlier),
        "offering_version_id": str(world.sandbox.offering_version_id),
        "subject_party_id": str(world.juan),
        "location_id": str(world.sandbox.location_id),
        "start_at": earlier_row[0].isoformat(),
        "end_at": earlier_row[1].isoformat(),
    }
    e2e_admin_conn.execute(
        "INSERT INTO request_engine.outbox_messages (organization_id, event_type, "
        "aggregate_kind, aggregate_id, payload) VALUES (%s, 'reservation.created.v1', "
        "'Reservation', %s, %s::jsonb)",
        (world.sandbox.organization_id, earlier, json.dumps(created_fact)),
    )
    await world.drain(e2e_session_factory)
    created_ids = world.outbox_ids("reservation.created.v1")
    assert created_ids and set(created_ids) <= set(world.publisher.published)

    await world.check_in(e2e_session_factory, visit)
    await world.drain(e2e_session_factory)
    assert [t["status"] for t in world.recalls(visit)] == ["pending"]

    # The earlier appointment's booking fact is delivered to the worker again.
    await world.redeliver(e2e_session_factory, created_ids)
    assert [(t["status"], t["dedupe_key"]) for t in world.recalls(visit)] == [
        ("pending", f"reservation:{visit}:follow-up:v1")
    ]
    pending_dispatch = e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.scheduled_actions sa "
        "JOIN request_engine.communication_tasks t ON t.id = sa.subject_id "
        "WHERE t.organization_id = %s AND t.source_id = %s AND t.purpose = 'follow_up_due' "
        "AND sa.action_type = 'dispatch_task' AND sa.status = 'pending'",
        (world.sandbox.organization_id, visit),
    ).fetchone()
    assert pending_dispatch == (1,)

    # A genuinely later appointment of the same service still withdraws it.
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, world.sandbox)
        await book_appointment(client, slots[0], world.juan, "agent", JUAN)
    await world.drain(e2e_session_factory)
    assert [t["status"] for t in world.recalls(visit)] == ["cancelled"]


NO_SHOW_POLICY: dict[str, object] = {
    "slot_step_minutes": 30,
    "attendance": {"no_show_after_minutes": 15},
}


async def wait_for_database_clock(conn: PgConnection, instant: datetime) -> None:
    """Let PostgreSQL's clock (the authority for no-show time) pass ``instant``."""
    while True:
        row = conn.execute("SELECT clock_timestamp() > %s", (instant,)).fetchone()
        assert row is not None
        if row[0]:
            return
        await asyncio.sleep(0.2)


@pytest.mark.asyncio
async def test_replayed_booking_fact_after_the_no_show_moment_keeps_the_no_show_action(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
    e2e_worker_session_factory: SessionFactory,
) -> None:
    """The booking fact is processed before start + no_show_after_minutes; a retry or
    replay after that moment must complete and leave the one no-show ScheduledAction
    exactly as it is: pending, leased by a worker, or already executed."""

    world = PipelineWorld(e2e_admin_conn, "noshowreplay")
    db_now = e2e_admin_conn.execute("SELECT date_trunc('second', clock_timestamp())").fetchone()
    assert db_now is not None
    # The no-show moment lands a few seconds after the first processing.
    start = cast(datetime, db_now[0]) - timedelta(minutes=15) + timedelta(seconds=10)
    reservation_id = world.seeded_visit_at(world.juan, start, NO_SHOW_POLICY)
    world.append_created_fact(reservation_id)
    await world.drain(e2e_session_factory)
    created_ids = world.outbox_ids("reservation.created.v1")
    assert len(created_ids) == 1 and created_ids[0] in world.publisher.published
    scheduled = world.no_show_actions(reservation_id)
    moment = start + timedelta(minutes=15)
    assert [(row[2], row[4]) for row in scheduled] == [(moment, "pending")]

    await wait_for_database_clock(e2e_admin_conn, moment)
    # Before the fix this raised ScheduledActionDedupeConflict: the fact failed for good.
    await world.redeliver(e2e_session_factory, created_ids)
    assert world.publisher.published.count(created_ids[0]) == 2
    assert world.no_show_actions(reservation_id) == scheduled

    # Claimed by the scheduled worker: a replay neither moves nor re-creates it.
    scheduler = PostgresScheduledActionWorker(e2e_worker_session_factory)
    lease = await world.claim_action(scheduler, cast(UUID, scheduled[0][0]))
    leased = world.no_show_actions(reservation_id)
    assert [row[4] for row in leased] == ["leased"]
    await world.redeliver(e2e_session_factory, created_ids)
    assert world.no_show_actions(reservation_id) == leased

    # Executed through the production handler under its claim fence, then replayed.
    handler = NoShowScheduledHandler(
        PostgresAttendanceCommands(e2e_session_factory), worker_principal_id=world.agent_id
    )
    state = await handler.handle(lease)
    assert state.outcome_status.value == "no_show"
    assert await scheduler.complete(lease) is True
    completed = world.no_show_actions(reservation_id)
    assert [row[4] for row in completed] == ["completed"]
    await world.drain(e2e_session_factory)  # the reservation.no_show_recorded.v1 fact
    await world.redeliver(e2e_session_factory, created_ids)
    await world.replay_all(e2e_session_factory)
    assert world.no_show_actions(reservation_id) == completed
    assert len(world.outbox_ids("reservation.no_show_recorded.v1")) == 1


@pytest.mark.asyncio
async def test_replayed_booking_fact_of_a_no_show_keeps_the_restored_recall(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
    e2e_worker_session_factory: SessionFactory,
) -> None:
    """The later appointment that suppressed a visit's recall is recorded as a no-show by
    the scheduled worker and the recall comes back. Replaying that appointment's booking
    fact (first processed after its no-show moment) completes and does not withdraw the
    restored recall: a no-show is not a return visit."""

    world = PipelineWorld(e2e_admin_conn, "noshowrecall")
    world.set_policy(FOLLOW_UP_POLICY, revision=1)
    visit = world.seeded_visit(world.juan, 3, {"slot_step_minutes": 30})
    later = world.seeded_visit(world.juan, 1, NO_SHOW_POLICY)
    world.append_created_fact(later)
    await world.drain(e2e_session_factory)
    created_ids = world.outbox_ids("reservation.created.v1")
    assert len(created_ids) == 1 and created_ids[0] in world.publisher.published
    scheduled = world.no_show_actions(later)
    assert [row[4] for row in scheduled] == ["pending"]

    await world.check_in(e2e_session_factory, visit)
    await world.drain(e2e_session_factory)
    assert world.recalls(visit) == []  # suppressed: a later appointment exists

    scheduler = PostgresScheduledActionWorker(e2e_worker_session_factory)
    lease = await world.claim_action(scheduler, cast(UUID, scheduled[0][0]))
    await NoShowScheduledHandler(
        PostgresAttendanceCommands(e2e_session_factory), worker_principal_id=world.agent_id
    ).handle(lease)
    assert await scheduler.complete(lease) is True
    await world.drain(e2e_session_factory)
    restored = [("pending", f"reservation:{visit}:follow-up:restored:{later}:v1")]
    assert [(t["status"], t["dedupe_key"]) for t in world.recalls(visit)] == restored
    completed = world.no_show_actions(later)
    assert [row[4] for row in completed] == ["completed"]

    # The no-show appointment's booking fact is delivered to the worker again.
    await world.redeliver(e2e_session_factory, created_ids)
    assert [(t["status"], t["dedupe_key"]) for t in world.recalls(visit)] == restored
    assert world.no_show_actions(later) == completed
    await world.replay_all(e2e_session_factory)
    assert [(t["status"], t["dedupe_key"]) for t in world.recalls(visit)] == restored
    assert world.no_show_actions(later) == completed
