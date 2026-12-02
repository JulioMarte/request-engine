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
from dataclasses import dataclass, replace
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
from request_engine.modules.communications.adapters.db.preference_store import (
    PostgresPreferenceCheck,
)
from request_engine.modules.communications.adapters.worker.delivery_outcome_events import (
    DeliveryOutcomeEventHandler,
)
from request_engine.modules.communications.contracts.notification_programs import (
    DueVerdict,
    OccurrenceRequest,
    ProgramStep,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.events.provider_events import ProviderEventLease
from request_engine.platform.scheduling.postgres import ScheduledActionLease
from request_engine.platform.worker.runtime import RejectedWorkError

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
        "- interval '1 minute', fire_at = NULL WHERE id = %s",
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


# --- N1 step conditions: pinned channel, reply signal, early spread, catch-up ---------

_QUESTION_AND_CALL = (
    ProgramStep("attendance_confirmation_request", offset_minutes=-120),
    ProgramStep(
        "attendance_confirmation_call",
        offset_minutes=-60,
        optional=True,
        channel="voice",
        unless_replied=True,
        render_extra={"call_after_minutes": 60},
    ),
)


def _switch_voice(conn: PgConnection, world: World, enabled: bool) -> None:
    principal = _uuid(
        conn,
        "INSERT INTO request_engine.principals (organization_id, principal_kind, "
        "external_subject) VALUES (%s, 'human', %s) RETURNING id",
        (world.organization_id, f"owner-{uuid4().hex}"),
    )
    conn.execute(
        "INSERT INTO request_engine.organization_delivery_settings (organization_id, "
        "settings, updated_by_principal_id) VALUES (%s, %s::jsonb, %s) "
        "ON CONFLICT (organization_id) DO UPDATE SET settings = EXCLUDED.settings",
        (
            world.organization_id,
            json.dumps({"channels": {"voice": {"enabled": enabled}}}),
            principal,
        ),
    )


async def _hand_over(sessions: SessionFactory, conn: PgConnection, world: World, task: UUID) -> str:
    """The real dispatch prepares the delivery; the provider then accepts it (SQL stands
    in for the provider's answer). Returns the delivery's provider idempotency key."""

    async with tenant_transaction(sessions, world.organization_id) as session:
        work = await prepare_dispatch(
            session,
            organization_id=world.organization_id,
            communication_task_id=task,
            configured_provider_keys=("webhook",),
        )
    assert work.send_request is not None
    conn.execute(
        "UPDATE request_engine.communication_deliveries SET status = 'accepted' WHERE id = %s",
        (work.delivery_id,),
    )
    return work.send_request.provider_idempotency_key


async def _report_reply(
    sessions: SessionFactory, world: World, payload: dict[str, object], provider: str = "webhook"
) -> None:
    await DeliveryOutcomeEventHandler(sessions)(
        ProviderEventLease(
            id=uuid4(),
            organization_id=world.organization_id,
            claim_token=uuid4(),
            provider_key=provider,
            connection_key="channels",
            provider_event_id=f"reply-{uuid4().hex}",
            payload_hash="x",
            payload=payload,
            attempt_count=1,
            lease_until=datetime.now(UTC) + timedelta(minutes=5),
        )
    )


@pytest.mark.asyncio
async def test_the_call_step_is_skipped_while_voice_is_off_and_never_written(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    anchor = _now(admin_conn) + timedelta(days=2)
    occurrence = await _open(command_session_factory, _request(world, anchor, _QUESTION_AND_CALL))
    question, call = (cast(UUID, s[0]) for s in _steps(admin_conn, occurrence))
    fire = _fire(command_session_factory)
    await fire.handle(_arrive(admin_conn, question))
    (task,) = (cast(UUID, row[0]) for row in _tasks(admin_conn, world))
    await _hand_over(command_session_factory, admin_conn, world, task)
    # No settings row: voice is off by default.
    await fire.handle(_arrive(admin_conn, call))
    assert [s[3:5] for s in _steps(admin_conn, occurrence)] == [
        ("created", None),
        ("skipped", "channel_disabled"),
    ]
    assert len(_tasks(admin_conn, world)) == 1


@pytest.mark.asyncio
async def test_a_reported_reply_skips_the_call_and_silence_places_it_on_voice(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    fire = _fire(command_session_factory)
    outcomes: list[tuple[Any, ...]] = []
    for replies in (True, False):
        world = _world(admin_conn)
        _switch_voice(admin_conn, world, True)
        anchor = _now(admin_conn) + timedelta(days=2)
        occurrence = await _open(
            command_session_factory, _request(world, anchor, _QUESTION_AND_CALL)
        )
        question, call = (cast(UUID, s[0]) for s in _steps(admin_conn, occurrence))
        await fire.handle(_arrive(admin_conn, question))
        (task,) = (cast(UUID, row[0]) for row in _tasks(admin_conn, world))
        key = await _hand_over(command_session_factory, admin_conn, world, task)
        if replies:
            reply: dict[str, object] = {
                "event_type": "reply_received",
                "dedupe_key": key,
                "received_at": _now(admin_conn).isoformat(),
                "provider_message_id": "wamid.REPLY1",
            }
            await _report_reply(command_session_factory, world, reply)
            await _report_reply(command_session_factory, world, reply)  # replay: one fact
            # Another provider key never resolves this delivery (tenant + provider scope).
            other = {**reply, "provider_message_id": "wamid.OTHER"}
            await _report_reply(command_session_factory, world, other, "other")
            assert admin_conn.execute(
                "SELECT count(*) FROM request_engine.communication_replies "
                "WHERE organization_id = %s",
                (world.organization_id,),
            ).fetchone() == (1,)
        await fire.handle(_arrive(admin_conn, call))
        outcomes.append(tuple(_steps(admin_conn, occurrence)[1][3:5]))
        if not replies:
            call_task = admin_conn.execute(
                "SELECT channel_policy, render_context->>'call_after_minutes' "
                "FROM request_engine.communication_tasks WHERE organization_id = %s "
                "AND purpose = 'attendance_confirmation_call'",
                (world.organization_id,),
            ).fetchone()
            assert call_task == ({"channels": ["voice"]}, "60")
    assert outcomes == [("skipped", "replied"), ("created", None)]


@pytest.mark.asyncio
async def test_a_call_with_no_question_handed_over_has_nothing_to_answer(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    _switch_voice(admin_conn, world, True)
    anchor = _now(admin_conn) + timedelta(days=2)
    occurrence = await _open(command_session_factory, _request(world, anchor, _QUESTION_AND_CALL))
    question, call = (cast(UUID, s[0]) for s in _steps(admin_conn, occurrence))
    fire = _fire(command_session_factory)
    await fire.handle(_arrive(admin_conn, question))  # written, never handed to a provider
    await fire.handle(_arrive(admin_conn, call))
    assert _steps(admin_conn, occurrence)[1][3:5] == ("skipped", "nothing_to_answer")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"received_at": "2026-11-12T10:00:00+00:00", "provider_message_id": "m"},
        {"dedupe_key": "k", "received_at": "yesterday", "provider_message_id": "m"},
        {"dedupe_key": "k", "received_at": "2026-11-12T10:00:00", "provider_message_id": "m"},
        {"dedupe_key": "k", "received_at": "2026-11-12T10:00:00+00:00"},
    ],
)
async def test_a_malformed_reply_report_is_rejected_as_typed_poison(
    admin_conn: PgConnection, command_session_factory: SessionFactory, payload: dict[str, object]
) -> None:
    world = _world(admin_conn)
    with pytest.raises(RejectedWorkError):
        await _report_reply(
            command_session_factory, world, {"event_type": "reply_received", **payload}
        )


@pytest.mark.asyncio
async def test_early_spread_fires_before_due_never_late_and_keeps_explicit_identity(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    anchor = _now(admin_conn) + timedelta(days=3)
    steps = tuple(
        ProgramStep(
            "appointment_reminder",
            offset_minutes=-minutes,
            early_spread=timedelta(minutes=15),
            render_extra={"minutes_before": minutes},
            dedupe_key=f"proof:{world.subject_id}:reminder:{minutes}:v1",
        )
        for minutes in (1440, 600, 300, 120, 60)
    )
    request = replace(
        _request(world, anchor, steps), task_source_id=world.subject_id, task_not_before=True
    )
    occurrence = await _open(command_session_factory, request)
    rows = admin_conn.execute(
        "SELECT s.id, s.due_at, COALESCE(s.fire_at, s.due_at), a.execute_at "
        "FROM request_engine.notification_steps s JOIN request_engine.scheduled_actions a "
        "ON a.subject_id = s.id WHERE s.occurrence_id = %s ORDER BY s.ordinal",
        (occurrence,),
    ).fetchall()
    # Independent oracle: anchor - minutes, and at most 15 minutes earlier.
    assert [row[1] for row in rows] == [
        anchor - timedelta(minutes=m) for m in (1440, 600, 300, 120, 60)
    ]
    for _, due, fire_at, execute_at in rows:
        assert due - timedelta(minutes=15) <= fire_at <= due
        assert execute_at == fire_at
    assert any(fire_at != due for _, due, fire_at, _ in rows)  # actually spread

    first = cast(UUID, rows[0][0])
    await _fire(command_session_factory).handle(_arrive(admin_conn, first))
    task = admin_conn.execute(
        "SELECT source_id, dedupe_key, render_context->>'minutes_before', not_before "
        "FROM request_engine.communication_tasks WHERE organization_id = %s",
        (world.organization_id,),
    ).fetchone()
    assert task is not None
    assert task[:3] == (world.subject_id, f"proof:{world.subject_id}:reminder:1440:v1", "1440")
    assert task[3] is not None  # the nominal instant (moved to now by the arrival helper)


@pytest.mark.asyncio
async def test_a_catch_up_step_already_due_fires_now_and_open_ended_has_no_deadline(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    attended = _now(admin_conn) - timedelta(days=40)
    steps = (ProgramStep("follow_up_due", offset_days=30, catch_up=True, open_ended=True),)
    occurrence = await _open(command_session_factory, _request(world, attended, steps))
    ((step_id, _, _, status, _, _, due_at),) = _steps(admin_conn, occurrence)
    assert status == "planned"
    assert due_at > attended + timedelta(days=30)  # moved to "now", not dropped
    assert admin_conn.execute(
        "SELECT expires_at FROM request_engine.notification_steps WHERE id = %s", (step_id,)
    ).fetchone() == (None,)
    late = _request(
        world, attended, (ProgramStep("follow_up_due", offset_days=30),), generation="2"
    )
    assert _steps(admin_conn, await _open(command_session_factory, late)) == []


# --- N2: preferences at fire and the global daily cap with priority ---------------------


def _owner_principal(conn: PgConnection, world: World) -> UUID:
    return _uuid(
        conn,
        "INSERT INTO request_engine.principals (organization_id, principal_kind, "
        "external_subject) VALUES (%s, 'human', %s) RETURNING id",
        (world.organization_id, f"staff-{uuid4().hex}"),
    )


def _other_task_today(conn: PgConnection, world: World, purpose: str) -> None:
    conn.execute(
        "INSERT INTO request_engine.communication_tasks (organization_id, "
        "recipient_party_id, purpose, source_kind, channel_policy, template_key, "
        "template_version, render_context, dedupe_key) VALUES (%s, %s, %s, 'Other', "
        "'{\"channels\": [\"whatsapp\"]}', 'x', 1, '{}', %s)",
        (world.organization_id, world.recipient_party_id, purpose, f"other-{uuid4().hex}"),
    )


@pytest.mark.asyncio
async def test_a_refused_category_skips_its_step_and_transactional_steps_still_go(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    admin_conn.execute(
        "INSERT INTO request_engine.communication_preferences (organization_id, party_id, "
        "category, channel, opted_in, consent_source, consent_at, recorded_by_principal_id) "
        "VALUES (%s, %s, 'billing', '*', false, 'patient_chat', clock_timestamp(), %s)",
        (world.organization_id, world.recipient_party_id, _owner_principal(admin_conn, world)),
    )
    anchor = _now(admin_conn) + timedelta(days=3)
    steps = (
        ProgramStep("payment_due_soon", offset_minutes=-120),
        ProgramStep("reservation_changed", offset_minutes=-60),
    )
    occurrence = await _open(command_session_factory, _request(world, anchor, steps))
    billing, change = (cast(UUID, s[0]) for s in _steps(admin_conn, occurrence))
    fire = _fire(command_session_factory, preference_check=PostgresPreferenceCheck())
    await fire.handle(_arrive(admin_conn, billing))
    await fire.handle(_arrive(admin_conn, change))
    assert [(s[3], s[4]) for s in _steps(admin_conn, occurrence)] == [
        ("skipped", "opted_out"),
        ("created", None),
    ]
    assert [row[4] for row in _tasks(admin_conn, world)] == ["reservation_changed"]


@pytest.mark.asyncio
async def test_the_daily_cap_keeps_room_for_more_urgent_steps_still_due_today(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    outcomes: list[tuple[Any, ...]] = []
    for urgent_later_today in (True, False):
        world = _world(admin_conn)
        principal = _owner_principal(admin_conn, world)
        admin_conn.execute(
            "INSERT INTO request_engine.organization_delivery_settings (organization_id, "
            "settings, updated_by_principal_id) VALUES (%s, %s::jsonb, %s)",
            (world.organization_id, json.dumps({"daily_cap_per_person": 2}), principal),
        )
        _other_task_today(admin_conn, world, "payment_overdue")  # n = 1
        now = _now(admin_conn)
        if urgent_later_today:
            # A more urgent (priority 30 < 70) step of another program still due today.
            end_of_day = datetime.combine(now.date() + timedelta(days=1), time(0), tzinfo=UTC)
            due = min(now + timedelta(minutes=5), end_of_day - timedelta(seconds=30))
            await _open(
                command_session_factory,
                _request(
                    world,
                    due + timedelta(minutes=60),
                    (ProgramStep("appointment_reminder", offset_minutes=-60),),
                    program_key="proof.urgent",
                ),
            )
        recall = await _open(
            command_session_factory,
            _request(
                world,
                now + timedelta(days=2),
                (ProgramStep("follow_up_due", offset_minutes=-60, optional=True),),
            ),
        )
        (step,) = _steps(admin_conn, recall)
        await _fire(command_session_factory).handle(_arrive(admin_conn, cast(UUID, step[0])))
        outcomes.append(tuple(_steps(admin_conn, recall)[0][3:5]))
    # n + h = 1 + 1 reaches the cap of 2 -> the optional recall yields; without the
    # urgent step still due today, 1 < 2 and it is written.
    assert outcomes == [("skipped", "fatigue_limited"), ("created", None)]


# --- N3: sender per category / purpose -------------------------------------------------


@pytest.mark.asyncio
async def test_the_sender_follows_purpose_then_category_rules_and_an_explicit_caller(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    admin_conn.execute(
        "INSERT INTO request_engine.organization_delivery_settings (organization_id, "
        "settings, updated_by_principal_id) VALUES (%s, %s::jsonb, %s)",
        (
            world.organization_id,
            json.dumps(
                {
                    "senders": [
                        {"category": "reminders", "purpose": None, "sender_hint": "inbox:a"},
                        {
                            "category": None,
                            "purpose": "appointment_reminder",
                            "sender_hint": "inbox:b",
                        },
                        {"category": "billing", "purpose": None, "sender_hint": "inbox:c"},
                    ]
                }
            ),
            _owner_principal(admin_conn, world),
        ),
    )
    anchor = _now(admin_conn) + timedelta(days=3)
    steps = (
        ProgramStep("appointment_reminder", offset_minutes=-180),  # purpose rule: b
        ProgramStep("attendance_confirmation_request", offset_minutes=-120),  # category: a
        ProgramStep("reservation_changed", offset_minutes=-60),  # transactional: none
    )
    occurrence = await _open(command_session_factory, _request(world, anchor, steps))
    explicit = await _open(
        command_session_factory,
        replace(
            _request(
                world,
                anchor,
                (ProgramStep("payment_due_soon", offset_minutes=-30),),
                program_key="proof.explicit",
            ),
            sender_hint="inbox:caller",
        ),
    )
    fire = _fire(command_session_factory)
    for step in (*_steps(admin_conn, occurrence), *_steps(admin_conn, explicit)):
        await fire.handle(_arrive(admin_conn, cast(UUID, step[0])))
    rows = admin_conn.execute(
        "SELECT s.purpose, s.sender_hint, t.sender_hint FROM request_engine.notification_steps s "
        "JOIN request_engine.communication_tasks t ON t.id = s.communication_task_id "
        "WHERE s.organization_id = %s ORDER BY s.due_at",
        (world.organization_id,),
    ).fetchall()
    assert [tuple(row) for row in rows] == [
        ("appointment_reminder", "inbox:b", "inbox:b"),
        ("attendance_confirmation_request", "inbox:a", "inbox:a"),
        ("reservation_changed", None, None),
        ("payment_due_soon", "inbox:caller", "inbox:caller"),  # the caller wins
    ]
    # Dispatch forwards it in the hand-off; a task without one resolves the rule then.
    task_id = cast(UUID, _tasks(admin_conn, world)[0][0])
    admin_conn.execute(
        "UPDATE request_engine.communication_tasks SET sender_hint = NULL WHERE id = %s",
        (task_id,),
    )
    async with tenant_transaction(command_session_factory, world.organization_id) as session:
        work = await prepare_dispatch(
            session,
            organization_id=world.organization_id,
            communication_task_id=task_id,
            configured_provider_keys=("webhook",),
        )
    assert work.send_request is not None
    assert work.send_request.sender_hint == "inbox:b"
