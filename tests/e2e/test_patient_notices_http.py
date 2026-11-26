"""Patient notices for business changes, closed days and follow-up recall (PostgreSQL 18).

Protected guarantees: INV-PATIENT-NOTICE-001, INV-HOLDER-RESERVATIONS-001,
INV-OUTBOX-001, INV-AUTHORITY-001.

Plausible defects that must turn this red:

* a patient who moved or cancelled their own appointment by chat (holder contact)
  receiving a "your appointment changed/was cancelled" notice;
* a staff/override reschedule or cancellation NOT producing the notice, or the notice
  missing the previous start, the service, the timezone or the professional;
* a pending change notice surviving the later cancellation of the same Reservation;
* a provider block or Location closure cancelling the appointments it covers, or
  notifying none / the wrong ones (outside the closed range, other resources);
* an appointment that sits inside a closure still getting its reminder / attendance
  request («le esperamos» on a closed day), a reminder already written and not yet sent
  surviving the closure, or the reminders of the new time missing after it moves;
* an organization that switched a purpose off still getting a task for it;
* an Outbox replay creating a second notice;
* the follow-up recall not scheduled at attended_at + N days, scheduled although a
  later appointment of the service exists, or surviving a new booking of the service;
* ``appointments_overview_mine`` leaking visits of Parties the sender does not hold.

Execution boundary: business commands run through the real ASGI app (booking,
reschedule, cancel) or the real owner command adapters (check-in, Location closure,
provider block) on the least-privilege application login. The Outbox rows those
commands wrote are fed to the real worker composition (lifecycle + patient-notice
handlers) with the same login, exactly as the worker does. The admin connection only
seeds the tenant, a past visit, the per-service follow-up rule and a disabled purpose,
and reads authoritative rows as the oracle.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from notification_steps import fire_steps, planned_steps

from request_engine.entrypoints.worker.outbox_runtime import (
    OutboxEvent,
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
from request_engine.modules.booking.adapters.db.resource_schedule_exception_commands import (
    PostgresResourceScheduleExceptionCommands,
)
from request_engine.modules.booking.application.commands.check_in_reservation import (
    CheckInReservationCommand,
    check_in_reservation,
)
from request_engine.modules.booking.application.commands.set_resource_schedule_exception import (
    SetResourceScheduleExceptionCommand,
)
from request_engine.modules.catalog.adapters.db.operational_profile_commands import (
    PostgresOperationalProfileCommands,
)
from request_engine.modules.catalog.application.commands.set_location_hours_exception import (
    SetLocationHoursExceptionCommand,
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
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext, PrincipalKind

from .operational_support import PgConnection
from .tenant_sandbox import TenantSandbox, client_with_actors, seed_tenant_sandbox

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
]

AGENT = frozenset(
    {
        "appointments.find_slots",
        "appointments.book",
        "appointments.read",
        "appointments.read_own",
        "appointments.cancel",
        "appointments.reschedule",
        "channels.attest_inbound_contact",
    }
)
JUAN, ANA = "+18095550601", "+18095550702"
DAY = datetime(2030, 1, 7, 13, 0, tzinfo=UTC)  # Monday 09:00 in Santo Domingo
TZ = "America/Santo_Domingo"


class World:
    def __init__(self, conn: PgConnection, sandbox: TenantSandbox) -> None:
        self.conn = conn
        self.sandbox = sandbox
        org = sandbox.organization_id
        self.agent_id = self.id(
            "INSERT INTO request_engine.principals (organization_id, principal_kind, "
            "external_subject) VALUES (%s, 'agent', %s) RETURNING id",
            (org, f"notices-{uuid4().hex}"),
        )
        self.juan, self.ana = self.party("Juan"), self.party("Ana")
        self.contact(self.juan, JUAN)
        self.contact(self.ana, ANA)
        # The business Party the agent configures supply/profile for (owner granted).
        for scope in ("operations.manage_supply", "operations.manage_profile"):
            conn.execute(
                "INSERT INTO request_engine.representations (organization_id, principal_id, "
                "represented_party_id, authority_kind, scope_key, valid_until) VALUES "
                "(%s, %s, %s, 'self', %s, clock_timestamp() + interval '1 day')",
                (org, self.agent_id, sandbox.party_id, scope),
            )

        def actor(capabilities: frozenset[str]) -> ActorContext:
            return ActorContext(
                organization_id=org,
                principal_id=self.agent_id,
                capabilities=capabilities,
                principal_kind=PrincipalKind.AGENT,
            )

        self.actors = {
            "agent": actor(AGENT),
            # Staff instruction relayed by the assistant: operator override, no patient
            # contact attested.
            "staff": actor(AGENT | {"appointments.subject_override"}),
        }
        self.processed: set[UUID] = set()

    def id(self, sql: str, params: tuple[object, ...]) -> UUID:
        row = self.conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
        assert row is not None
        return cast(UUID, row[0])

    def party(self, name: str) -> UUID:
        return self.id(
            "INSERT INTO request_engine.parties (organization_id, party_kind, display_name, "
            "source_kind) VALUES (%s, 'person', %s, 'operator') RETURNING id",
            (self.sandbox.organization_id, name),
        )

    def contact(self, party_id: UUID, value: str) -> None:
        self.conn.execute(
            "INSERT INTO request_engine.party_contact_points (organization_id, party_id, "
            "channel, normalized_value, verified, source_kind) "
            "VALUES (%s, %s, 'whatsapp', %s, true, 'operator')",
            (self.sandbox.organization_id, party_id, value),
        )

    def tasks(self, reservation_id: object, purpose: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT status, template_key, render_context, channel_policy, not_before, "
            "expires_at, recipient_party_id, dedupe_key FROM request_engine.communication_tasks "
            "WHERE organization_id = %s AND source_id = %s AND purpose = %s ORDER BY created_at",
            (self.sandbox.organization_id, UUID(str(reservation_id)), purpose),
        ).fetchall()
        keys = (
            "status",
            "template_key",
            "render_context",
            "channel_policy",
            "not_before",
            "expires_at",
            "recipient_party_id",
            "dedupe_key",
        )
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def past_visit(self, subject: UUID, hours_ago: int) -> UUID:
        """A visit that already happened today (seeded: booking in the past is refused)."""
        start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=hours_ago)
        end = start + timedelta(minutes=30)
        policy = json.dumps({"slot_step_minutes": 30})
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
                    policy,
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
        """Run every new Outbox fact of the tenant through the real worker handlers."""
        composition = PatientNoticeComposition(
            reader=PostgresReservationNoticeReader(sessions),
            notices=PostgresPatientNoticeIntent(
                sessions, follow_up_guard=PostgresFollowUpRecallGuard()
            ),
        )
        lifecycle = ReservationLifecycleOutboxHandler(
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
        )
        fenced = lifecycle.handlers()
        plain = PatientNoticeOutboxHandler(composition).handlers()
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
            event = OutboxEvent(
                id=event_id,
                organization_id=self.sandbox.organization_id,
                event_type=cast(str, row[1]),
                schema_version=cast(int, row[2]),
                aggregate_kind=cast(str | None, row[3]),
                aggregate_id=cast(UUID | None, row[4]),
                payload=cast(dict[str, object], row[5]),
            )
            if event.event_type in fenced:
                await fenced[event.event_type](event, uuid4())
                handled += 1
            elif event.event_type in plain:
                await plain[event.event_type](event)
                handled += 1
        return handled

    async def replay_all(self, sessions: SessionFactory) -> None:
        self.processed.clear()
        await self.drain(sessions)

    def steps(self, source_id: object, purpose: str | None = None) -> list[dict[str, Any]]:
        """Planned notification steps (reminders, attendance, call, recall) of a subject."""
        return planned_steps(self.conn, self.sandbox.organization_id, source_id, purpose)

    async def fire_steps(
        self, sessions: SessionFactory, source_id: object | None = None, purpose: str | None = None
    ) -> int:
        """The planned steps' moments arrive (real fire handler and Booking guards)."""
        return await fire_steps(
            self.conn, sessions, self.sandbox.organization_id, source_id, purpose
        )


def notice_headers(token: str, contact: str | None, key: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if contact is not None:
        headers["X-RE-Inbound-Contact"] = f"whatsapp:{contact}"
    if key:
        headers["Idempotency-Key"] = uuid4().hex
    return headers


async def appointment_slots(client: AsyncClient, sandbox: TenantSandbox) -> list[dict[str, Any]]:
    response = await client.get(
        "/v1/appointments/slots",
        params={
            "offering_version_id": str(sandbox.offering_version_id),
            "location_id": str(sandbox.location_id),
            "window_start": DAY.isoformat(),
            "window_end": (DAY + timedelta(hours=3)).isoformat(),
        },
        headers=notice_headers("agent", None),
    )
    assert response.status_code == 200, response.text
    return cast(list[dict[str, Any]], response.json())


async def book_appointment(
    client: AsyncClient, option: dict[str, Any], party: UUID, token: str, contact: str | None
) -> dict[str, Any]:
    response = await client.post(
        "/v1/appointments",
        json={"option_id": option["option_id"], "subject_party_id": str(party)},
        headers=notice_headers(token, contact, key=True),
    )
    assert response.status_code in (200, 201), response.text
    return cast(dict[str, Any], response.json())


async def reschedule_appointment(
    client: AsyncClient,
    reservation: dict[str, Any],
    option: dict[str, Any],
    token: str,
    contact: str | None,
) -> dict[str, Any]:
    response = await client.post(
        f"/v1/appointments/{reservation['id']}/reschedule",
        json={"option_id": option["option_id"], "expected_revision": reservation["revision"]},
        headers=notice_headers(token, contact, key=True),
    )
    assert response.status_code == 200, response.text
    return cast(dict[str, Any], response.json())


async def cancel_appointment(
    client: AsyncClient, reservation: dict[str, Any], token: str, contact: str | None
) -> dict[str, Any]:
    response = await client.post(
        f"/v1/appointments/{reservation['id']}/cancel",
        json={"expected_revision": reservation["revision"]},
        headers=notice_headers(token, contact, key=True),
    )
    assert response.status_code == 200, response.text
    return cast(dict[str, Any], response.json())


def reservation_status(conn: PgConnection, reservation_id: object) -> str:
    row = conn.execute(
        "SELECT status FROM request_engine.reservations WHERE id = %s",
        (UUID(str(reservation_id)),),
    ).fetchone()
    assert row is not None
    return cast(str, row[0])


@pytest.mark.asyncio
async def test_business_changes_notify_patient_but_own_changes_do_not(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "notices"))
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, world.sandbox)
        assert len(slots) >= 5
        juan = await book_appointment(client, slots[0], world.juan, "agent", JUAN)

        # Juan moves his own appointment by chat: holder contact -> no notice.
        juan = await reschedule_appointment(client, juan, slots[1], "agent", JUAN)
        await world.drain(e2e_session_factory)
        assert world.tasks(juan["id"], "reservation_changed") == []

        # Staff moves it (override, no patient contact): one notice with what a text needs.
        before = juan
        juan = await reschedule_appointment(client, juan, slots[2], "staff", None)
        await world.drain(e2e_session_factory)
        changed = world.tasks(juan["id"], "reservation_changed")
        assert len(changed) == 1
        notice = changed[0]
        assert notice["status"] == "pending"
        assert notice["template_key"] == "reservation_changed.rescheduled"
        assert notice["recipient_party_id"] == world.juan
        context = notice["render_context"]
        assert context["reason"] == "rescheduled_by_business"
        assert datetime.fromisoformat(context["previous_start_at"]) == datetime.fromisoformat(
            before["start_at"]
        )
        assert datetime.fromisoformat(context["start_at"]) == datetime.fromisoformat(
            juan["start_at"]
        )
        assert context["revision"] == juan["revision"]
        assert context["timezone"] == TZ
        assert context["service_name"].startswith("Offering ")
        assert context["offering_id"] == str(world.sandbox.offering_id)
        assert context["resource_names"] and context["resource_names"][0].startswith("Resource ")
        assert context["reservation_id"] == juan["id"]
        # No organization policy and no service channels: the patient default ladder.
        assert notice["channel_policy"] == {"channels": ["whatsapp", "sms", "email"]}
        assert notice["expires_at"] == datetime.fromisoformat(juan["start_at"])

        # Replaying every Outbox fact creates nothing new.
        await world.replay_all(e2e_session_factory)
        assert len(world.tasks(juan["id"], "reservation_changed")) == 1

        # Staff cancels: cancellation notice; the pending change notice is withdrawn.
        await cancel_appointment(client, juan, "staff", None)
        await world.drain(e2e_session_factory)
        cancelled = world.tasks(juan["id"], "reservation_cancelled")
        assert [(t["status"], t["template_key"]) for t in cancelled] == [
            ("pending", "reservation_cancelled")
        ]
        assert cancelled[0]["render_context"]["reason"] == "cancelled_by_business"
        assert [t["status"] for t in world.tasks(juan["id"], "reservation_changed")] == [
            "cancelled"
        ]
        dispatch = e2e_admin_conn.execute(
            "SELECT count(*) FROM request_engine.scheduled_actions sa "
            "JOIN request_engine.communication_tasks t ON t.id = sa.subject_id "
            "WHERE t.source_id = %s AND t.purpose = 'reservation_cancelled' "
            "AND sa.action_type = 'dispatch_task' AND sa.status = 'pending'",
            (UUID(juan["id"]),),
        ).fetchone()
        assert dispatch == (1,)

        # Ana cancels her own appointment by chat: no cancellation notice.
        ana = await book_appointment(client, slots[3], world.ana, "agent", ANA)
        await cancel_appointment(client, ana, "agent", ANA)
        await world.drain(e2e_session_factory)
        assert world.tasks(ana["id"], "reservation_cancelled") == []

        # The organization switched cancellation notices off: staff cancels, no task.
        e2e_admin_conn.execute(
            "INSERT INTO request_engine.organization_channel_policies (organization_id, "
            "purpose, enabled, channel_policy, revision) "
            "VALUES (%s, 'reservation_cancelled', false, "
            '\'{"channels": ["whatsapp"]}\'::jsonb, 1)',
            (world.sandbox.organization_id,),
        )
        ana = await book_appointment(client, slots[3], world.ana, "staff", None)
        await cancel_appointment(client, ana, "staff", None)
        await world.drain(e2e_session_factory)
        assert world.tasks(ana["id"], "reservation_cancelled") == []
        assert reservation_status(e2e_admin_conn, ana["id"]) == "cancelled"


@pytest.mark.asyncio
async def test_closed_day_and_provider_block_notify_without_cancelling(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "closure"))
    sandbox = world.sandbox
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, sandbox)
        early = await book_appointment(client, slots[0], world.juan, "agent", JUAN)
        late = await book_appointment(client, slots[4], world.ana, "agent", ANA)
    await world.drain(e2e_session_factory)

    # Provider block over the first hour only: Juan's appointment, not Ana's.
    revision = e2e_admin_conn.execute(
        "SELECT availability_revision FROM request_engine.resources WHERE id = %s",
        (sandbox.resource_id,),
    ).fetchone()
    assert revision is not None
    block = await PostgresResourceScheduleExceptionCommands(
        e2e_session_factory
    ).set_resource_schedule_exception(
        SetResourceScheduleExceptionCommand(
            organization_id=sandbox.organization_id,
            principal_id=world.agent_id,
            authority_party_id=sandbox.party_id,
            resource_id=sandbox.resource_id,
            start_at=DAY,
            end_at=DAY + timedelta(hours=1),
            exception_kind="unavailable",
            expected_resource_availability_revision=cast(int, revision[0]),
            idempotency_key=f"block-{uuid4().hex}",
            reason="Doctora en congreso",
        )
    )
    await world.drain(e2e_session_factory)
    early_notices = world.tasks(early["id"], "reservation_changed")
    assert [t["template_key"] for t in early_notices] == ["reservation_changed.day_closed"]
    context = early_notices[0]["render_context"]
    assert context["reason"] == "day_closed"
    assert context["closure_kind"] == "resource_unavailable"
    assert context["closure_id"] == str(block.exception_id)
    assert "Doctora" not in json.dumps(context)  # the free-text reason never leaves
    assert datetime.fromisoformat(context["start_at"]) == datetime.fromisoformat(early["start_at"])
    assert world.tasks(late["id"], "reservation_changed") == []
    assert reservation_status(e2e_admin_conn, early["id"]) == "confirmed"

    # The whole Location closes that day: Ana is told too; Juan is not told twice.
    location_revision = e2e_admin_conn.execute(
        "SELECT operational_revision FROM request_engine.locations WHERE id = %s",
        (sandbox.location_id,),
    ).fetchone()
    assert location_revision is not None
    await PostgresOperationalProfileCommands(e2e_session_factory).set_location_hours_exception(
        SetLocationHoursExceptionCommand(
            organization_id=sandbox.organization_id,
            principal_id=world.agent_id,
            authority_party_id=sandbox.party_id,
            location_id=sandbox.location_id,
            start_at=DAY - timedelta(hours=13),
            end_at=DAY + timedelta(hours=11),
            exception_kind="unavailable",
            expected_operational_revision=cast(int, location_revision[0]),
            idempotency_key=f"closed-{uuid4().hex}",
            reason="Feriado",
        )
    )
    await world.drain(e2e_session_factory)
    late_notices = world.tasks(late["id"], "reservation_changed")
    assert [t["render_context"]["closure_kind"] for t in late_notices] == ["location_closed"]
    assert len(world.tasks(early["id"], "reservation_changed")) == 2  # one per closure
    await world.replay_all(e2e_session_factory)
    assert len(world.tasks(early["id"], "reservation_changed")) == 2
    assert len(world.tasks(late["id"], "reservation_changed")) == 1
    assert {
        reservation_status(e2e_admin_conn, early["id"]),
        reservation_status(e2e_admin_conn, late["id"]),
    } == {"confirmed"}


def _reminder_tasks(world: World, reservation_id: object) -> list[tuple[str, str, str]]:
    """(purpose, status, start told) of the reminder-program tasks of an appointment."""
    rows = world.conn.execute(
        "SELECT purpose, status, render_context->>'start_at' "
        "FROM request_engine.communication_tasks WHERE organization_id = %s "
        "AND source_id = %s AND purpose IN ('appointment_reminder', "
        "'attendance_confirmation_request', 'attendance_confirmation_call') ORDER BY created_at",
        (world.sandbox.organization_id, UUID(str(reservation_id))),
    ).fetchall()
    return [(cast(str, row[0]), cast(str, row[1]), cast(str, row[2])) for row in rows]


@pytest.mark.asyncio
async def test_an_appointment_inside_a_closure_gets_no_reminder_until_it_moves(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """Simulated week 2026-11: the doctor closed Thursday, nothing was cancelled, and the
    patient who had not yet taken another day got «Le recordamos su cita… Le esperamos»
    that Thursday. Juan is inside the block, Ana (same day, later) is the control."""

    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "closed-reminder"))
    sandbox = world.sandbox
    # The service reminds one day before (the policy ledger, as the panel writes it).
    e2e_admin_conn.execute(
        "INSERT INTO request_engine.offering_version_booking_policies (organization_id, "
        "offering_version_id, revision, booking_policy) VALUES (%s, %s, 1, %s::jsonb)",
        (
            sandbox.organization_id,
            sandbox.offering_version_id,
            json.dumps(
                {
                    "slot_step_minutes": 30,
                    "communications": {
                        "reminders_before_minutes": [1440],
                        "channel_policy": {"channels": ["whatsapp"]},
                    },
                }
            ),
        ),
    )
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, sandbox)
        juan = await book_appointment(client, slots[0], world.juan, "agent", JUAN)
        ana = await book_appointment(client, slots[4], world.ana, "agent", ANA)
        await world.drain(e2e_session_factory)
        juan_steps = world.steps(juan["id"])
        assert juan_steps and world.steps(ana["id"])  # both have reminders planned

        # The professional will not be there for the first hour: Juan's time, not Ana's.
        revision = e2e_admin_conn.execute(
            "SELECT availability_revision FROM request_engine.resources WHERE id = %s",
            (sandbox.resource_id,),
        ).fetchone()
        assert revision is not None
        await PostgresResourceScheduleExceptionCommands(
            e2e_session_factory
        ).set_resource_schedule_exception(
            SetResourceScheduleExceptionCommand(
                organization_id=sandbox.organization_id,
                principal_id=world.agent_id,
                authority_party_id=sandbox.party_id,
                resource_id=sandbox.resource_id,
                start_at=DAY,
                end_at=DAY + timedelta(hours=1),
                exception_kind="unavailable",
                expected_resource_availability_revision=cast(int, revision[0]),
                idempotency_key=f"block-{uuid4().hex}",
            )
        )
        await world.drain(e2e_session_factory)
        assert reservation_status(e2e_admin_conn, juan["id"]) == "confirmed"

        # Every reminder moment arrives: nothing is written for Juan's closed time.
        await world.fire_steps(e2e_session_factory)
        skipped = planned_steps(
            e2e_admin_conn,
            sandbox.organization_id,
            juan["id"],
            statuses=("planned", "created", "skipped", "cancelled"),
        )
        assert {(step["status"], step["skip_reason"]) for step in skipped} == {
            ("skipped", "inside_closure")
        }
        assert len(skipped) == len(juan_steps)
        assert _reminder_tasks(world, juan["id"]) == []
        ana_tasks = _reminder_tasks(world, ana["id"])
        assert ana_tasks and {status for _, status, _ in ana_tasks} == {"pending"}

        # Juan takes another time outside the block: its reminders work normally.
        open_after_block = await appointment_slots(client, sandbox)
        assert all(
            datetime.fromisoformat(slot["start_at"]) >= DAY + timedelta(hours=1)
            for slot in open_after_block
        )
        moved = await reschedule_appointment(client, juan, open_after_block[0], "agent", JUAN)
        await world.drain(e2e_session_factory)
        assert world.steps(moved["id"])
        await world.fire_steps(e2e_session_factory, moved["id"])
        moved_tasks = _reminder_tasks(world, moved["id"])
        assert moved_tasks and {status for _, status, _ in moved_tasks} == {"pending"}
        assert {datetime.fromisoformat(start) for _, _, start in moved_tasks} == {
            datetime.fromisoformat(moved["start_at"])
        }

        # Then the whole day closes: the reminders already written and not yet sent
        # (Ana's and Juan's new ones) are withdrawn with their dispatch.
        location_revision = e2e_admin_conn.execute(
            "SELECT operational_revision FROM request_engine.locations WHERE id = %s",
            (sandbox.location_id,),
        ).fetchone()
        assert location_revision is not None
        await PostgresOperationalProfileCommands(e2e_session_factory).set_location_hours_exception(
            SetLocationHoursExceptionCommand(
                organization_id=sandbox.organization_id,
                principal_id=world.agent_id,
                authority_party_id=sandbox.party_id,
                location_id=sandbox.location_id,
                start_at=DAY - timedelta(hours=13),
                end_at=DAY + timedelta(hours=11),
                exception_kind="unavailable",
                expected_operational_revision=cast(int, location_revision[0]),
                idempotency_key=f"closed-{uuid4().hex}",
            )
        )
        await world.drain(e2e_session_factory)
        for reservation in (ana, moved):
            statuses = {status for _, status, _ in _reminder_tasks(world, reservation["id"])}
            assert statuses == {"cancelled"}, reservation["id"]
        assert e2e_admin_conn.execute(
            "SELECT count(*) FROM request_engine.scheduled_actions sa "
            "JOIN request_engine.communication_tasks t ON t.id = sa.subject_id "
            "WHERE t.organization_id = %s AND t.purpose IN ('appointment_reminder', "
            "'attendance_confirmation_request', 'attendance_confirmation_call') "
            "AND sa.action_type = 'dispatch_task' AND sa.status = 'pending'",
            (sandbox.organization_id,),
        ).fetchone() == (0,)
        assert {
            reservation_status(e2e_admin_conn, ana["id"]),
            reservation_status(e2e_admin_conn, moved["id"]),
        } == {"confirmed"}


@pytest.mark.asyncio
async def test_follow_up_recall_and_overview(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "followup"))
    sandbox = world.sandbox
    # The per-service rule the owner set (catalog booking-policy override revision 1).
    e2e_admin_conn.execute(
        "INSERT INTO request_engine.offering_version_booking_policies (organization_id, "
        "offering_version_id, revision, booking_policy) VALUES (%s, %s, 1, %s::jsonb)",
        (
            sandbox.organization_id,
            sandbox.offering_version_id,
            json.dumps({"slot_step_minutes": 30, "communications": {"follow_up_after_days": 180}}),
        ),
    )
    attendance = PostgresAttendanceCommands(e2e_session_factory)

    async def check_in(reservation_id: UUID) -> None:
        await check_in_reservation(
            attendance,
            CheckInReservationCommand(
                organization_id=sandbox.organization_id,
                principal_id=world.agent_id,
                reservation_id=reservation_id,
                source_key="test:desk",
                idempotency_key=f"checkin-{uuid4().hex}",
                expected_revision=1,
                allow_subject_override=True,
            ),
        )

    def recall_steps(visit: UUID) -> list[tuple[Any, ...]]:
        """(step status, template, due, render_context, fire instant, spread seconds)."""
        return [
            tuple(row)
            for row in e2e_admin_conn.execute(
                "SELECT s.status, s.template_key, s.due_at, o.render_context, a.execute_at, "
                "s.dispatch_spread_seconds FROM request_engine.notification_steps s "
                "JOIN request_engine.notification_occurrences o ON o.id = s.occurrence_id "
                "JOIN request_engine.scheduled_actions a ON a.subject_id = s.id "
                "WHERE o.source_kind = 'ReservationFollowUp' AND o.source_id = %s "
                "ORDER BY s.created_at",
                (visit,),
            ).fetchall()
        ]

    juan_visit = world.past_visit(world.juan, hours_ago=1)
    await check_in(juan_visit)
    await world.drain(e2e_session_factory)
    # N1: the recall is a planned scheduler step until its moment (no task yet).
    assert world.tasks(juan_visit, "follow_up_due") == []
    recall = recall_steps(juan_visit)
    assert len(recall) == 1
    checked_in = e2e_admin_conn.execute(
        "SELECT checked_in_at FROM request_engine.reservation_attendance WHERE reservation_id = %s",
        (juan_visit,),
    ).fetchone()
    assert checked_in is not None
    status, template, due_at, context, fire_at, spread = recall[0]
    due = checked_in[0] + timedelta(days=180)
    assert (status, template, due_at) == ("planned", "follow_up_due", due)
    assert context["follow_up_after_days"] == 180
    assert datetime.fromisoformat(context["last_visit_at"]) == checked_in[0]
    assert context["offering_id"] == str(sandbox.offering_id)
    assert context["timezone"] == TZ
    assert "start_at" not in context
    # The recall's due instant stays exact; the task it writes then dispatches within
    # its anti-ban window after it (INV-SEND-SPREAD-001: 0-60 min).
    assert (fire_at, spread) == (due, 3600)
    await world.replay_all(e2e_session_factory)
    assert len(recall_steps(juan_visit)) == 1

    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await appointment_slots(client, sandbox)
        # Ana already has her return visit booked, then is seen today: no recall.
        await book_appointment(client, slots[1], world.ana, "agent", ANA)
        await world.drain(e2e_session_factory)
        ana_visit = world.past_visit(world.ana, hours_ago=2)
        await check_in(ana_visit)
        await world.drain(e2e_session_factory)
        assert world.tasks(ana_visit, "follow_up_due") == []
        assert recall_steps(ana_visit) == []

        # Overview: Juan sees his upcoming appointment and his last visit, nothing of Ana.
        juan_next = await book_appointment(client, slots[0], world.juan, "agent", JUAN)
        window = {
            "window_start": (DAY - timedelta(days=1)).isoformat(),
            "window_end": (DAY + timedelta(days=30)).isoformat(),
        }
        overview = await client.get(
            "/v1/appointments/mine/overview", params=window, headers=notice_headers("agent", JUAN)
        )
        assert overview.status_code == 200, overview.text
        body = overview.json()
        assert [item["id"] for item in body["upcoming"]] == [juan_next["id"]]
        assert [
            (v["reservation_id"], v["offering"]["offering_id"], v["authority_mode"])
            for v in body["last_visits"]
        ] == [(str(juan_visit), str(sandbox.offering_id), "holder_contact")]
        assert datetime.fromisoformat(body["last_visits"][0]["visited_at"]) == checked_in[0]
        missing = await client.get(
            "/v1/appointments/mine/overview", headers=notice_headers("agent", None)
        )
        assert missing.status_code == 400, missing.text

        # Juan books the return visit himself: the pending recall is withdrawn.
        await world.drain(e2e_session_factory)
        assert [step[0] for step in recall_steps(juan_visit)] == ["cancelled"]
        assert world.tasks(juan_visit, "follow_up_due") == []
