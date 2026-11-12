"""The one notification scheduler on PostgreSQL 18 (N1, INV-NOTIFICATION-PROGRAM-001).

Protected guarantee: a domain opens a notification occurrence in its own transaction;
each step becomes at most one CommunicationTask, only after the owner confirms it is
still due (skips are recorded with a reason, nothing is written); a new generation or a
domain stop cancels planned steps, their fire actions and still-pending tasks atomically;
a stored business program overrides or switches off the domain default; quiet hours
apply to the tasks steps write; optional steps respect the daily fatigue guard counted
across every program and purpose; the step fire serializes behind the domain root.

Plausible defects that must turn this red: a retried fire writing a second task; a
replayed open adding steps; a stale generation still sending; a stop that leaves a
pending task or a pending fire action; a skipped step that still writes a task; a step
task escaping quiet hours; an optional step ignoring contacts made by other programs (or
a mandatory step being fatigue-limited, a behavior change); a fire that reads the
domain before a concurrent stop commits and sends anyway.

Execution boundary: the real scheduler and step fire on the least-privilege application
login (RLS). The owner's due check is a test double AT the contract boundary (the
``SubjectDueCheck`` a domain implements): it locks a Party row as its domain root and
answers from it. The admin connection seeds the tenant, recipient and preconditions and
reads rows; it never writes the outcome under test.
"""

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
import pytest
from psycopg import Connection
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.communications.adapters.db.delivery_store import prepare_dispatch
from request_engine.modules.communications.adapters.db.notification_scheduler import (
    NotificationStepFire,
    PostgresNotificationScheduler,
)
from request_engine.modules.communications.contracts.notification_programs import (
    DueVerdict,
    OccurrenceRequest,
    ProgramStep,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.scheduling.postgres import ScheduledActionLease

pytestmark = [pytest.mark.postgres, pytest.mark.invariant, pytest.mark.contract]

PgConnection = Connection[Any]
SD = "America/Santo_Domingo"
KIND = "ProofSubject"


@dataclass
class World:
    organization_id: UUID
    recipient_party_id: UUID
    subject_id: UUID  # a Party row standing in for the domain root


class PartyRootDueCheck:
    """A domain's ``SubjectDueCheck``: locks its root row, answers from its state."""

    async def still_due(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        source_id: UUID,
        generation: str,
        purpose: str,
    ) -> DueVerdict:
        session = cast(AsyncSession, transaction)
        active = (
            await session.execute(
                text(
                    "SELECT active FROM request_engine.parties WHERE organization_id = :org "
                    "AND id = :id FOR UPDATE"
                ),
                {"org": organization_id, "id": source_id},
            )
        ).scalar_one()
        if not active:
            return DueVerdict("subject_closed")
        return DueVerdict(None, {"generation": generation, "purpose": purpose})


def _uuid(conn: PgConnection, sql: str, params: tuple[object, ...]) -> UUID:
    row = conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
    assert row is not None
    return cast(UUID, row[0])


def _world(conn: PgConnection) -> World:
    suffix = uuid4().hex
    org = _uuid(
        conn,
        "INSERT INTO request_engine.organizations (organization_key, display_name) "
        "VALUES (%s, %s) RETURNING id",
        (f"programs-{suffix}", f"Programs {suffix}"),
    )
    recipient = _uuid(
        conn,
        "INSERT INTO request_engine.parties (organization_id, party_kind, display_name) "
        "VALUES (%s, 'person', 'Ana') RETURNING id",
        (org,),
    )
    conn.execute(
        "INSERT INTO request_engine.party_contact_points (organization_id, party_id, channel, "
        "normalized_value, verified, active) VALUES (%s, %s, 'whatsapp', %s, true, true)",
        (org, recipient, f"+1809{suffix[:7]}"),
    )
    subject = _uuid(
        conn,
        "INSERT INTO request_engine.parties (organization_id, party_kind, display_name) "
        "VALUES (%s, 'organization', 'Subject root') RETURNING id",
        (org,),
    )
    return World(org, recipient, subject)


def _now(conn: PgConnection) -> datetime:
    row = conn.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    return cast(datetime, row[0])


def _request(
    world: World,
    anchor: datetime,
    steps: tuple[ProgramStep, ...],
    *,
    generation: str = "1",
    program_key: str = "proof.program",
) -> OccurrenceRequest:
    return OccurrenceRequest(
        organization_id=world.organization_id,
        program_key=program_key,
        source_kind=KIND,
        source_id=world.subject_id,
        generation=generation,
        anchor_at=anchor,
        timezone=SD,
        recipient_party_id=world.recipient_party_id,
        steps=steps,
        task_source_kind="ProofNotice",
        task_dedupe_prefix="proof-notice",
        render_context={"snapshot": True},
    )


async def _open(sessions: SessionFactory, request: OccurrenceRequest) -> UUID:
    async with tenant_transaction(sessions, request.organization_id) as session:
        return await PostgresNotificationScheduler().open_occurrence(session, request)


def _steps(conn: PgConnection, occurrence_id: UUID) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT id, ordinal, purpose, status, skip_reason, communication_task_id, due_at "
            "FROM request_engine.notification_steps WHERE occurrence_id = %s ORDER BY ordinal",
            (occurrence_id,),
        ).fetchall()
    ]


def _arrive(conn: PgConnection, step_id: UUID) -> ScheduledActionLease:
    """The step's moment arrives and a worker leases its fire action (SQL stands in for
    the clock and the claim loop; the handler under test is the real one)."""

    conn.execute(
        "UPDATE request_engine.notification_steps SET due_at = clock_timestamp() "
        "- interval '1 minute' WHERE id = %s",
        (step_id,),
    )
    claim = uuid4()
    row = conn.execute(
        "UPDATE request_engine.scheduled_actions SET status = 'leased', claim_token = %s, "
        "lease_until = clock_timestamp() + interval '5 minutes', attempt_count = 1 "
        "WHERE owner_module = 'communications' AND subject_id = %s "
        "RETURNING id, organization_id, payload",
        (claim, step_id),
    ).fetchone()
    assert row is not None
    return ScheduledActionLease(
        id=row[0],
        organization_id=row[1],
        claim_token=claim,
        owner_module="communications",
        action_type="notification_step.fire",
        action_version=1,
        subject_kind="NotificationStep",
        subject_id=step_id,
        payload=cast(dict[str, object], row[2]),
        attempt_count=1,
        lease_until=datetime.now(UTC) + timedelta(minutes=5),
    )


def _tasks(conn: PgConnection, world: World) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT id, source_id, dedupe_key, status, purpose, render_context "
            "FROM request_engine.communication_tasks WHERE organization_id = %s "
            "AND source_kind = 'ProofNotice' ORDER BY created_at",
            (world.organization_id,),
        ).fetchall()
    ]


def _fire(sessions: SessionFactory, **kwargs: Any) -> NotificationStepFire:
    return NotificationStepFire(sessions, {KIND: PartyRootDueCheck()}, **kwargs)


_LADDER = (
    ProgramStep("appointment_reminder", offset_minutes=-24 * 60),
    ProgramStep("attendance_confirmation_request", offset_minutes=-2 * 60),
)


@pytest.mark.asyncio
async def test_open_is_idempotent_and_a_step_writes_one_task_with_its_identity(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    anchor = _now(admin_conn) + timedelta(days=3)
    occurrence = await _open(command_session_factory, _request(world, anchor, _LADDER))
    assert await _open(command_session_factory, _request(world, anchor, _LADDER)) == occurrence
    steps = _steps(admin_conn, occurrence)
    # Independent oracle: anchor - 24 h and anchor - 2 h.
    assert [(s[1], s[2], s[3], s[6]) for s in steps] == [
        (1, "appointment_reminder", "planned", anchor - timedelta(hours=24)),
        (2, "attendance_confirmation_request", "planned", anchor - timedelta(hours=2)),
    ]
    fire_actions = admin_conn.execute(
        "SELECT count(*) FROM request_engine.scheduled_actions WHERE subject_kind = "
        "'NotificationStep' AND organization_id = %s AND status = 'pending'",
        (world.organization_id,),
    ).fetchone()
    assert fire_actions == (2,)

    first = cast(UUID, steps[0][0])
    fire = _fire(command_session_factory)
    await fire.handle(_arrive(admin_conn, first))
    await fire.handle(_arrive(admin_conn, first))  # a retried lease
    tasks = _tasks(admin_conn, world)
    assert len(tasks) == 1
    task_id, source, dedupe, status, purpose, context = tasks[0]
    assert (source, dedupe, status, purpose) == (
        first,
        f"proof-notice:{first}:v1",
        "pending",
        "appointment_reminder",
    )
    assert context == {"generation": "1", "purpose": "appointment_reminder"}  # owner's words
    assert _steps(admin_conn, occurrence)[0][3:6] == ("created", None, task_id)
    dispatches = admin_conn.execute(
        "SELECT count(*) FROM request_engine.scheduled_actions WHERE subject_id = %s "
        "AND action_type = 'dispatch_task'",
        (task_id,),
    ).fetchone()
    assert dispatches == (1,)


@pytest.mark.asyncio
async def test_new_generation_and_domain_stop_cancel_every_pending_effect(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    anchor = _now(admin_conn) + timedelta(days=3)
    old = await _open(command_session_factory, _request(world, anchor, _LADDER))
    first, second = (cast(UUID, s[0]) for s in _steps(admin_conn, old))
    await _fire(command_session_factory).handle(_arrive(admin_conn, first))
    written = _tasks(admin_conn, world)[0][0]

    moved = anchor + timedelta(days=1)
    new = await _open(command_session_factory, _request(world, moved, _LADDER, generation="2"))
    assert admin_conn.execute(
        "SELECT status, stop_reason FROM request_engine.notification_occurrences WHERE id = %s",
        (old,),
    ).fetchone() == ("stopped", "superseded")
    assert [s[3] for s in _steps(admin_conn, old)] == ["created", "cancelled"]
    assert admin_conn.execute(
        "SELECT status FROM request_engine.communication_tasks WHERE id = %s", (written,)
    ).fetchone() == ("cancelled",)
    assert admin_conn.execute(
        "SELECT status FROM request_engine.scheduled_actions WHERE subject_id = %s", (second,)
    ).fetchone() == ("cancelled",)
    assert [s[3] for s in _steps(admin_conn, new)] == ["planned", "planned"]

    async with tenant_transaction(command_session_factory, world.organization_id) as session:
        cancelled = await PostgresNotificationScheduler().stop_occurrences(
            session,
            organization_id=world.organization_id,
            source_kind=KIND,
            source_id=world.subject_id,
            reason="paid",
        )
    assert cancelled == 2
    assert [s[3] for s in _steps(admin_conn, new)] == ["cancelled", "cancelled"]
    assert admin_conn.execute(
        "SELECT status, stop_reason FROM request_engine.notification_occurrences WHERE id = %s",
        (new,),
    ).fetchone() == ("stopped", "paid")
    assert admin_conn.execute(
        "SELECT count(*) FROM request_engine.scheduled_actions WHERE organization_id = %s "
        "AND subject_kind = 'NotificationStep' AND status = 'pending'",
        (world.organization_id,),
    ).fetchone() == (0,)
    # A lease that raced the stop writes nothing.
    await _fire(command_session_factory).handle(
        _arrive(admin_conn, cast(UUID, _steps(admin_conn, new)[0][0]))
    )
    assert len(_tasks(admin_conn, world)) == 1


@pytest.mark.asyncio
async def test_a_step_no_longer_due_or_switched_off_is_skipped_with_its_reason(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    anchor = _now(admin_conn) + timedelta(days=3)
    occurrence = await _open(command_session_factory, _request(world, anchor, _LADDER))
    first, second = (cast(UUID, s[0]) for s in _steps(admin_conn, occurrence))
    admin_conn.execute(
        "UPDATE request_engine.parties SET active = false WHERE id = %s", (world.subject_id,)
    )
    await _fire(command_session_factory).handle(_arrive(admin_conn, first))
    admin_conn.execute(
        "UPDATE request_engine.parties SET active = true WHERE id = %s", (world.subject_id,)
    )
    # The organization switched the purpose off (organization channel policy row).
    admin_conn.execute(
        "INSERT INTO request_engine.organization_channel_policies (organization_id, purpose, "
        "enabled, channel_policy, revision) VALUES "
        "(%s, 'attendance_confirmation_request', false, %s::jsonb, 1)",
        (world.organization_id, json.dumps({"channels": ["whatsapp"]})),
    )
    await _fire(command_session_factory).handle(_arrive(admin_conn, second))
    assert [(s[3], s[4], s[5]) for s in _steps(admin_conn, occurrence)] == [
        ("skipped", "subject_closed", None),
        ("skipped", "purpose_disabled", None),
    ]
    assert _tasks(admin_conn, world) == []
    assert admin_conn.execute(
        "SELECT status FROM request_engine.notification_occurrences WHERE id = %s",
        (occurrence,),
    ).fetchone() == ("completed",)


@pytest.mark.asyncio
async def test_a_step_task_still_honors_quiet_hours(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    local_now = _now(admin_conn).astimezone(ZoneInfo(SD))
    start = (local_now - timedelta(hours=1)).replace(second=0, microsecond=0)
    end = (local_now + timedelta(hours=2)).replace(second=0, microsecond=0)
    admin_conn.execute(
        "INSERT INTO request_engine.organization_quiet_hours (organization_id, enabled, "
        "local_start, local_end, timezone, revision) VALUES (%s, true, %s, %s, %s, 1)",
        (
            world.organization_id,
            start.time().replace(tzinfo=None),
            end.time().replace(tzinfo=None),
            SD,
        ),
    )
    anchor = _now(admin_conn) + timedelta(days=5)
    steps = (ProgramStep("follow_up_due", offset_days=-1, local_time=time(10, 0)),)
    occurrence = await _open(command_session_factory, _request(world, anchor, steps))
    step = cast(UUID, _steps(admin_conn, occurrence)[0][0])
    await _fire(command_session_factory).handle(_arrive(admin_conn, step))
    task_id = cast(UUID, _tasks(admin_conn, world)[0][0])
    admin_conn.execute(
        "UPDATE request_engine.communication_tasks SET render_context = render_context || "
        "jsonb_build_object('timezone', %s::text) WHERE id = %s",
        (SD, task_id),
    )
    async with tenant_transaction(command_session_factory, world.organization_id) as session:
        work = await prepare_dispatch(
            session,
            organization_id=world.organization_id,
            communication_task_id=task_id,
            configured_provider_keys=("provider-a",),
        )
    assert work.skip_reason == "quiet_hours_deferred"
    assert admin_conn.execute(
        "SELECT quiet_hours_decision FROM request_engine.communication_tasks WHERE id = %s",
        (task_id,),
    ).fetchone() == ("deferred_to_window_end",)


@pytest.mark.asyncio
async def test_fatigue_counts_every_program_and_only_limits_optional_steps(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    # Five contacts already made today by other programs and purposes.
    for index in range(5):
        admin_conn.execute(
            "INSERT INTO request_engine.communication_tasks (organization_id, "
            "recipient_party_id, purpose, source_kind, channel_policy, template_key, "
            "template_version, render_context, dedupe_key) VALUES (%s, %s, %s, 'Other', "
            "'{\"channels\": [\"whatsapp\"]}', 'x', 1, '{}', %s)",
            (
                world.organization_id,
                world.recipient_party_id,
                ("payment_overdue", "queue_called", "follow_up_due")[index % 3],
                f"other-{uuid4().hex}",
            ),
        )
    anchor = _now(admin_conn) + timedelta(days=3)
    steps = (
        ProgramStep("appointment_reminder", offset_minutes=-60, optional=True),
        ProgramStep("attendance_confirmation_request", offset_minutes=-30),
    )
    occurrence = await _open(command_session_factory, _request(world, anchor, steps))
    optional, mandatory = (cast(UUID, s[0]) for s in _steps(admin_conn, occurrence))
    fire = _fire(command_session_factory)
    await fire.handle(_arrive(admin_conn, optional))
    await fire.handle(_arrive(admin_conn, mandatory))
    assert [(s[3], s[4]) for s in _steps(admin_conn, occurrence)] == [
        ("skipped", "fatigue_limited"),
        ("created", None),
    ]


@pytest.mark.asyncio
async def test_a_stored_business_program_overrides_or_switches_off_the_default(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    anchor = _now(admin_conn) + timedelta(days=10)
    admin_conn.execute(
        "INSERT INTO request_engine.notification_programs (organization_id, program_key, "
        "enabled, steps) VALUES (%s, 'proof.custom', true, %s::jsonb), "
        "(%s, 'proof.off', false, '[]')",
        (
            world.organization_id,
            json.dumps([ProgramStep("payment_due_soon", offset_days=-7).as_data()]),
            world.organization_id,
        ),
    )
    custom = await _open(
        command_session_factory, _request(world, anchor, _LADDER, program_key="proof.custom")
    )
    assert [(s[2], s[6]) for s in _steps(admin_conn, custom)] == [
        ("payment_due_soon", anchor - timedelta(days=7))
    ]
    off = await _open(
        command_session_factory, _request(world, anchor, _LADDER, program_key="proof.off")
    )
    assert _steps(admin_conn, off) == []
    assert admin_conn.execute(
        "SELECT status, stop_reason FROM request_engine.notification_occurrences WHERE id = %s",
        (off,),
    ).fetchone() == ("stopped", "program_disabled")


@pytest.mark.asyncio
async def test_the_fire_waits_for_a_concurrent_domain_change_and_then_skips(
    admin_conn: PgConnection, command_session_factory: SessionFactory, pg_conninfo: str
) -> None:
    world = _world(admin_conn)
    anchor = _now(admin_conn) + timedelta(days=3)
    occurrence = await _open(command_session_factory, _request(world, anchor, _LADDER))
    step = cast(UUID, _steps(admin_conn, occurrence)[0][0])
    lease = _arrive(admin_conn, step)

    domain: PgConnection = psycopg.connect(pg_conninfo)
    try:
        # The domain command holds its root (e.g. a payment in progress).
        domain.execute(
            "SELECT 1 FROM request_engine.parties WHERE id = %s FOR UPDATE", (world.subject_id,)
        )
        fire = asyncio.create_task(_fire(command_session_factory).handle(lease))
        for _ in range(200):  # deterministic: wait until the fire is blocked on the root
            waiting = admin_conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND query LIKE '%%FROM request_engine.parties%%FOR UPDATE%%'"
            ).fetchone()
            if waiting is not None and waiting[0] > 0:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the step fire never waited for the domain root")
        assert not fire.done()
        domain.execute(
            "UPDATE request_engine.parties SET active = false WHERE id = %s", (world.subject_id,)
        )
        domain.commit()
        await asyncio.wait_for(fire, timeout=30)
    finally:
        domain.close()
    assert _steps(admin_conn, occurrence)[0][3:5] == ("skipped", "subject_closed")
    assert _tasks(admin_conn, world) == []
