"""Organization quiet hours for patient notices on PostgreSQL 18 (INV-QUIET-HOURS-001).

Plausible defects that must turn this red:

* a follow-up / business-change notice sent inside the quiet window, or deferred to the
  wrong instant (wrong local day, wrong zone), or deferred twice on a repeated prepare;
* every deferred notice released at the same second (no anti-ban spread), outside its
  45-minute release window, or at a different instant on a repeated prepare;
* a reminder whose appointment or expiry comes before the window end being held back
  (it must go now, recorded as kept_for_deadline), or one that can wait NOT deferred;
* the switched-off setting still deferring; a task without any known local clock
  being deferred on a guessed zone;
* the configure command overwriting a newer revision, replaying a different body,
  or succeeding without the operations.manage_profile Representation.

Execution boundary: the real ``prepare_dispatch`` and the real configure/read store on
the least-privilege application login. The admin connection seeds the tenant, the
recipient and pending tasks (the dispatch input, never its outcome) and reads rows.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from psycopg import Connection

from request_engine.modules.communications.adapters.db.delivery_store import (
    DeliveryWorkKind,
    prepare_dispatch,
)
from request_engine.modules.communications.adapters.db.quiet_hours_store import (
    PostgresQuietHoursStore,
)
from request_engine.modules.communications.application.commands.set_quiet_hours import (
    QuietHoursQuery,
    SetQuietHoursCommand,
    set_quiet_hours,
)
from request_engine.modules.communications.application.errors import QuietHoursRevisionConflict
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.errors import IdempotencyConflict
from request_engine.platform.security.operational_authority import (
    MANAGE_OPERATIONAL_PROFILE_SCOPE,
)

pytestmark = [pytest.mark.postgres, pytest.mark.invariant, pytest.mark.contract]

PgConnection = Connection[Any]
SD = "America/Santo_Domingo"


@dataclass
class QuietWorld:
    organization_id: UUID
    principal_id: UUID
    authority_party_id: UUID
    recipient_party_id: UUID


def _uuid(conn: PgConnection, sql: str, params: tuple[object, ...]) -> UUID:
    row = conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
    assert row is not None
    return cast(UUID, row[0])


def _world(conn: PgConnection, *, representation: bool = True) -> QuietWorld:
    suffix = uuid4().hex
    org = _uuid(
        conn,
        "INSERT INTO request_engine.organizations (organization_key, display_name) "
        "VALUES (%s, %s) RETURNING id",
        (f"quiet-{suffix}", f"Quiet {suffix}"),
    )
    principal = _uuid(
        conn,
        "INSERT INTO request_engine.principals (organization_id, principal_kind, "
        "external_subject) VALUES (%s, 'agent', %s) RETURNING id",
        (org, f"operator-{suffix}"),
    )
    for capability in ("communications.configure", "communications.read_configuration"):
        conn.execute(
            "INSERT INTO request_engine.principal_authority_grants "
            "(organization_id,principal_id,principal_plane,authority_plane,capability_key, "
            "granted_by_principal_id,provenance_kind,provenance_reference) "
            "VALUES (%s,%s,'tenant','operational',%s,%s,'operator','proof:quiet-hours')",
            (org, principal, capability, principal),
        )
    authority = _uuid(
        conn,
        "INSERT INTO request_engine.parties (organization_id, party_kind, display_name) "
        "VALUES (%s, 'organization', 'Clinic') RETURNING id",
        (org,),
    )
    if representation:
        conn.execute(
            "INSERT INTO request_engine.representations (organization_id, principal_id, "
            "represented_party_id, authority_kind, scope_key, valid_until) VALUES "
            "(%s, %s, %s, 'delegated', %s, clock_timestamp() + interval '1 day')",
            (org, principal, authority, MANAGE_OPERATIONAL_PROFILE_SCOPE),
        )
    recipient = _uuid(
        conn,
        "INSERT INTO request_engine.parties (organization_id, party_kind, display_name) "
        "VALUES (%s, 'person', 'Juan') RETURNING id",
        (org,),
    )
    conn.execute(
        "INSERT INTO request_engine.party_contact_points (organization_id, party_id, channel, "
        "normalized_value, verified, active) VALUES (%s, %s, 'whatsapp', %s, true, true)",
        (org, recipient, f"+1809{suffix[:7]}"),
    )
    return QuietWorld(org, principal, authority, recipient)


def _db_now(conn: PgConnection) -> datetime:
    row = conn.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    return cast(datetime, row[0])


def _task(
    conn: PgConnection,
    world: QuietWorld,
    *,
    purpose: str,
    render_context: dict[str, object],
    expires_at: datetime | None = None,
) -> UUID:
    return _uuid(
        conn,
        "INSERT INTO request_engine.communication_tasks (organization_id, recipient_party_id, "
        "purpose, source_kind, channel_policy, template_key, template_version, render_context, "
        "dedupe_key, expires_at) VALUES (%s, %s, %s, 'Test', '{\"channels\": [\"whatsapp\"]}', "
        "'test_template', 1, %s::jsonb, %s, %s) RETURNING id",
        (
            world.organization_id,
            world.recipient_party_id,
            purpose,
            json.dumps(render_context),
            f"quiet-{uuid4().hex}",
            expires_at,
        ),
    )


def _command(world: QuietWorld, **overrides: object) -> SetQuietHoursCommand:
    values: dict[str, object] = {
        "organization_id": world.organization_id,
        "principal_id": world.principal_id,
        "authority_party_id": world.authority_party_id,
        "enabled": True,
        "local_start": time(21, 0),
        "local_end": time(7, 0),
        "timezone": None,
        "expected_revision": 0,
        "idempotency_key": f"quiet-{uuid4().hex}",
    }
    values.update(overrides)
    return SetQuietHoursCommand(**values)  # type: ignore[arg-type]


async def _window_around_now(
    conn: PgConnection, sessions: SessionFactory, world: QuietWorld, *, enabled: bool = True
) -> datetime:
    """Configure a window from one hour ago to two hours ahead (local SD clock); return
    the expected window end, computed independently of the production helper."""

    local_now = _db_now(conn).astimezone(ZoneInfo(SD))
    start = (local_now - timedelta(hours=1)).replace(second=0, microsecond=0)
    end = (local_now + timedelta(hours=2)).replace(second=0, microsecond=0)
    await set_quiet_hours(
        PostgresQuietHoursStore(sessions),
        _command(
            world,
            enabled=enabled,
            local_start=start.time().replace(tzinfo=None),
            local_end=end.time().replace(tzinfo=None),
        ),
    )
    return end.astimezone(UTC)


async def _prepare(sessions: SessionFactory, world: QuietWorld, task_id: UUID) -> Any:
    async with tenant_transaction(sessions, world.organization_id) as session:
        return await prepare_dispatch(
            session,
            organization_id=world.organization_id,
            communication_task_id=task_id,
            configured_provider_keys=("provider-a",),
        )


RELEASE_SPREAD = timedelta(minutes=45)


def _decision_and_actions(conn: PgConnection, task_id: UUID) -> tuple[Any, list[datetime], int]:
    decision = conn.execute(
        "SELECT quiet_hours_decision FROM request_engine.communication_tasks WHERE id = %s",
        (task_id,),
    ).fetchone()
    assert decision is not None
    actions = [
        cast(datetime, row[0])
        for row in conn.execute(
            "SELECT execute_at FROM request_engine.scheduled_actions WHERE subject_id = %s "
            "AND action_type = 'dispatch_task' AND status = 'pending' ORDER BY execute_at",
            (task_id,),
        ).fetchall()
    ]
    deliveries = conn.execute(
        "SELECT count(*) FROM request_engine.communication_deliveries "
        "WHERE communication_task_id = %s",
        (task_id,),
    ).fetchone()
    assert deliveries is not None
    return decision[0], actions, cast(int, deliveries[0])


@pytest.mark.asyncio
async def test_quiet_hours_configuration_is_revisioned_idempotent_and_authorized(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    store = PostgresQuietHoursStore(command_session_factory)
    query = QuietHoursQuery(world.organization_id, world.principal_id, world.authority_party_id)
    default = await store.read_quiet_hours(query)
    assert (default.configured, default.enabled, default.revision) == (False, True, 0)
    assert (default.local_start, default.local_end) == (time(21, 0), time(7, 0))

    first = _command(world, local_start=time(20, 30), local_end=time(8, 0), timezone=SD)
    created = await set_quiet_hours(store, first)
    assert (created.revision, created.local_start, created.timezone) == (1, time(20, 30), SD)
    assert await set_quiet_hours(store, first) == created  # same key + body replays
    with pytest.raises(IdempotencyConflict):
        await set_quiet_hours(store, _command(world, idempotency_key=first.idempotency_key))
    with pytest.raises(QuietHoursRevisionConflict):
        await set_quiet_hours(store, _command(world, expected_revision=0))
    off = await set_quiet_hours(store, _command(world, enabled=False, expected_revision=1))
    assert (off.enabled, off.revision) == (False, 2)
    with pytest.raises(ValueError):
        await set_quiet_hours(store, _command(world, local_end=time(21, 0), expected_revision=2))
    row = admin_conn.execute(
        "SELECT enabled, revision FROM request_engine.organization_quiet_hours "
        "WHERE organization_id = %s",
        (world.organization_id,),
    ).fetchone()
    assert row == (False, 2)
    audits = admin_conn.execute(
        "SELECT count(*) FROM request_engine.audit_records WHERE organization_id = %s "
        "AND command_name = 'communications.set_quiet_hours'",
        (world.organization_id,),
    ).fetchone()
    assert audits == (2,)

    # Without the operations.manage_profile Representation nothing is written.
    stranger = _world(admin_conn, representation=False)
    with pytest.raises(Exception) as denied:
        await set_quiet_hours(store, _command(stranger))
    assert not isinstance(denied.value, QuietHoursRevisionConflict)
    assert admin_conn.execute(
        "SELECT count(*) FROM request_engine.organization_quiet_hours WHERE organization_id = %s",
        (stranger.organization_id,),
    ).fetchone() == (0,)


@pytest.mark.asyncio
async def test_notice_inside_window_moves_to_window_end_once(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    window_end = await _window_around_now(admin_conn, command_session_factory, world)
    now = _db_now(admin_conn)
    for purpose in ("follow_up_due", "reservation_changed", "reservation_cancelled"):
        # Even a deadline before the window end does not make these go at night.
        task_id = _task(
            admin_conn,
            world,
            purpose=purpose,
            render_context={"timezone": SD, "start_at": (now + timedelta(minutes=30)).isoformat()},
            expires_at=now + timedelta(minutes=30) if purpose != "follow_up_due" else None,
        )
        work = await _prepare(command_session_factory, world, task_id)
        assert (work.kind, work.skip_reason) == (DeliveryWorkKind.SKIP, "quiet_hours_deferred")
        assert _decision_and_actions(admin_conn, task_id) == (
            "deferred_to_window_end",
            [window_end],
            0,
        )
        # A repeated prepare inside the window schedules nothing new.
        await _prepare(command_session_factory, world, task_id)
        assert _decision_and_actions(admin_conn, task_id)[1] == [window_end]


@pytest.mark.asyncio
async def test_reminder_goes_now_when_waiting_would_pass_the_appointment(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    window_end = await _window_around_now(admin_conn, command_session_factory, world)
    now = _db_now(admin_conn)
    soon = now + timedelta(minutes=30)
    urgent = _task(
        admin_conn,
        world,
        purpose="appointment_reminder",
        render_context={"timezone": SD, "start_at": soon.isoformat()},
        expires_at=soon,
    )
    work = await _prepare(command_session_factory, world, urgent)
    assert work.kind is DeliveryWorkKind.SEND
    decision, _, deliveries = _decision_and_actions(admin_conn, urgent)
    assert (decision, deliveries) == ("kept_for_deadline", 1)

    later = now + timedelta(hours=5)
    can_wait = _task(
        admin_conn,
        world,
        purpose="appointment_confirmation",
        render_context={"timezone": SD, "start_at": later.isoformat()},
        expires_at=later,
    )
    work = await _prepare(command_session_factory, world, can_wait)
    assert work.skip_reason == "quiet_hours_deferred"
    decision, actions, deliveries = _decision_and_actions(admin_conn, can_wait)
    assert (decision, deliveries) == ("deferred_to_window_end", 0)
    # Released at the window end plus its anti-ban offset (INV-SEND-SPREAD-001).
    assert len(actions) == 1
    assert window_end <= actions[0] <= window_end + RELEASE_SPREAD


@pytest.mark.asyncio
async def test_deferred_notices_are_released_spread_not_in_a_burst(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    """INV-SEND-SPREAD-001: a night's deferred notices leave over 45 minutes, each at a
    stable instant (a repeated prepare adds nothing and moves nothing)."""

    world = _world(admin_conn)
    window_end = await _window_around_now(admin_conn, command_session_factory, world)
    far = _db_now(admin_conn) + timedelta(days=2)
    tasks = [
        _task(
            admin_conn,
            world,
            purpose="reservation_changed",
            render_context={"timezone": SD, "start_at": far.isoformat()},
            expires_at=far,
        )
        for _ in range(12)
    ]
    releases: dict[UUID, datetime] = {}
    for task_id in tasks:
        work = await _prepare(command_session_factory, world, task_id)
        assert work.skip_reason == "quiet_hours_deferred"
        decision, actions, deliveries = _decision_and_actions(admin_conn, task_id)
        assert (decision, len(actions), deliveries) == ("deferred_to_window_end", 1, 0)
        releases[task_id] = actions[0]
    assert all(window_end <= at <= window_end + RELEASE_SPREAD for at in releases.values())
    assert len(set(releases.values())) >= 10  # 12 tasks, 2701 possible seconds
    for task_id in tasks:
        await _prepare(command_session_factory, world, task_id)
        assert _decision_and_actions(admin_conn, task_id)[1] == [releases[task_id]]


@pytest.mark.asyncio
async def test_switched_off_window_and_unknown_clock_do_not_defer(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _world(admin_conn)
    await _window_around_now(admin_conn, command_session_factory, world)
    no_clock = _task(admin_conn, world, purpose="reservation_changed", render_context={})
    work = await _prepare(command_session_factory, world, no_clock)
    assert work.kind is DeliveryWorkKind.SEND
    assert _decision_and_actions(admin_conn, no_clock)[0] is None

    off_world = _world(admin_conn)
    await _window_around_now(admin_conn, command_session_factory, off_world, enabled=False)
    task_id = _task(admin_conn, off_world, purpose="follow_up_due", render_context={"timezone": SD})
    work = await _prepare(command_session_factory, off_world, task_id)
    assert work.kind is DeliveryWorkKind.SEND
    assert _decision_and_actions(admin_conn, task_id)[0] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", ["queue_turn_no_show", "appointment_no_show"])
async def test_no_show_offer_inside_the_window_is_dropped_never_sent(
    admin_conn: PgConnection, command_session_factory: SessionFactory, purpose: str
) -> None:
    """Audit 2026-12-01 (INV-NO-SHOW-REBOOK-001): a «no vino» offer whose send falls inside
    the quiet window is cancelled, never sent and never moved to the next morning, even
    with a deadline that the old ``shift`` rule kept it for (end of the local day).
    Defect: a delivery attempt, a dispatch scheduled for the window end, or a task left
    pending."""

    world = _world(admin_conn)
    await _window_around_now(admin_conn, command_session_factory, world)
    now = _db_now(admin_conn)
    task_id = _task(
        admin_conn,
        world,
        purpose=purpose,
        render_context={"timezone": SD, "start_at": (now - timedelta(hours=1)).isoformat()},
        expires_at=now + timedelta(minutes=50),
    )
    work = await _prepare(command_session_factory, world, task_id)
    assert (work.kind, work.skip_reason) == (DeliveryWorkKind.SKIP, "quiet_hours_expired")
    assert _decision_and_actions(admin_conn, task_id) == ("expired_in_quiet_hours", [], 0)
    status = admin_conn.execute(
        "SELECT status FROM request_engine.communication_tasks WHERE id = %s", (task_id,)
    ).fetchone()
    assert status == ("cancelled",)
    # A repeated prepare (a stale dispatch action) sends nothing either.
    again = await _prepare(command_session_factory, world, task_id)
    assert again.kind is DeliveryWorkKind.SKIP
    assert _decision_and_actions(admin_conn, task_id)[2] == 0
