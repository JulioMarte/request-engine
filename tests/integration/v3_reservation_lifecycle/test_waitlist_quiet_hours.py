"""Waitlist offers never go out inside the patient quiet hours (PostgreSQL 18).

Protected guarantee: INV-DEFAULT-BOOKING-POLICY-001 (slot recovery on by default, offers
never sent inside the organization's quiet hours; audit 2026-12-01). The default
«Equilibrado» policy turns recovery on with 30-minute offers; before this fix a time
freed at 22:00 was offered at 22:00 and every expiry offered the next patient all night.

Plausible defects that must turn this red:

* an offer (hold, SlotOffer or ``slot_offer_available`` task) created while the clock is
  inside the window;
* the deferred offer scheduled at the wrong instant (not the window end) or never issued
  when the window ends;
* a deferred offer scheduled although the candidate would not have the whole 30 minutes
  plus the service's minimum lead before the slot starts;
* a decline (or expiry) at night offering the next candidate at night.

Execution boundary: the real Booking decline/release read, the real Queue recovery,
slot-offer commands and ScheduledAction handler with the real Communications notification
intent, on the application login; the deferred action is claimed through the real
fenced scheduler claim on the worker login. The admin connection seeds the world, sets the
organization's quiet window around the database clock (the night, independent of the hour
the suite runs), makes the deferred action due when the window has ended (time travel of
a precondition, never of an outcome) and reads the authoritative rows.
"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest

from request_engine.entrypoints.worker.outbox_runtime import OutboxEvent
from request_engine.entrypoints.worker.slot_offer_notice_events import (
    SlotOfferNoticeDroppedHandler,
)
from request_engine.modules.booking.adapters.db.attendance_commands import (
    PostgresAttendanceCommands,
)
from request_engine.modules.booking.adapters.db.lifecycle_reader import (
    PostgresReservationLifecycleReader,
)
from request_engine.modules.booking.adapters.db.slot_offer_capacity import (
    PostgresSlotOfferCapacity,
)
from request_engine.modules.booking.application.commands.record_attendance import (
    decline_attendance,
)
from request_engine.modules.communications.adapters.db.delivery_store import prepare_dispatch
from request_engine.modules.communications.adapters.db.slot_offer_intent import (
    PostgresSlotOfferNotificationIntent,
)
from request_engine.modules.communications.adapters.worker.scheduled_delivery import (
    CommunicationDeliveryScheduledHandler,
)
from request_engine.modules.communications.contracts.delivery import (
    ProviderDeliveryResult,
    ProviderDeliveryStatus,
    ProviderLookupRequest,
    ProviderSendRequest,
)
from request_engine.modules.queue.adapters.db.released_slot_recovery import (
    PostgresReleasedSlotRecovery,
)
from request_engine.modules.queue.adapters.db.slot_offer_commands import PostgresSlotOfferCommands
from request_engine.modules.queue.adapters.db.waitlist_commands import PostgresWaitlistCommands
from request_engine.modules.queue.adapters.worker.slot_offer_expiry import (
    SlotOfferExpiryScheduledHandler,
)
from request_engine.modules.queue.application.commands.create_slot_opportunity import (
    CreateSlotOpportunityCommand,
    create_slot_opportunity,
)
from request_engine.modules.queue.application.commands.decline_slot_offer import (
    DeclineSlotOfferCommand,
    decline_slot_offer,
)
from request_engine.modules.queue.application.commands.expire_slot_offer import (
    ExpireSlotOfferCommand,
    expire_slot_offer,
)
from request_engine.modules.queue.application.commands.offer_next_waitlist_candidate import (
    OfferNextWaitlistCandidateCommand,
    offer_next_waitlist_candidate,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.scheduling.postgres import (
    PostgresScheduledActionWorker,
    ScheduledActionLease,
)
from request_engine.platform.worker.runtime import LeaseLostWorkError

from .test_reservation_lifecycle import (
    LifecycleFixture,
    PgConnection,
    _fixture,  # pyright: ignore[reportPrivateUsage]
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.postgres,
    pytest.mark.invariant,
    pytest.mark.adversarial,
]

SD = "America/Santo_Domingo"
DEFERRED = "waitlist.offer_after_quiet_hours"
SPREAD = timedelta(minutes=45)
# Far enough for window end (+2 h) + spread (<= 45 min) + 30 min + the 2-hour lead.
SIX_HOURS = (timedelta(hours=6), timedelta(hours=7), timedelta(hours=8))
# More than the 2-hour lead away now, less than 2 h 30 min after the window end.
THREE_HOURS = (timedelta(hours=2, minutes=30), timedelta(hours=3), timedelta(hours=3, minutes=45))
POLICY: dict[str, object] = {
    "attendance": {"decline_action": "cancel"},
    "slot_recovery": {"enabled": True, "minimum_lead_minutes": 120},
}


def _db_now(conn: PgConnection) -> datetime:
    row = conn.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    return cast(datetime, row[0])


def _slot_start(conn: PgConnection, *ahead: timedelta) -> datetime:
    """The first candidate distance whose 30-minute slot stays inside one local day (the
    world's availability is 00:00-23:59 of the slot's weekday): the proof never depends on
    the hour it runs at."""

    zone = ZoneInfo(SD)
    now = _db_now(conn).astimezone(UTC).replace(second=0, microsecond=0)
    for distance in ahead:
        start = now + distance
        start += timedelta(minutes=(-start.minute) % 15)
        local = start.astimezone(zone)
        if local.date() == (local + timedelta(minutes=30)).date() and local.hour < 23:
            return start
    raise AssertionError("no candidate slot inside one local day")


def _set_window(conn: PgConnection, org: UUID, start: datetime, end: datetime) -> None:
    zone = ZoneInfo(SD)
    conn.execute(
        "UPDATE request_engine.organization_quiet_hours SET enabled = true, local_start = %s, "
        "local_end = %s, revision = revision + 1 WHERE organization_id = %s",
        (
            start.astimezone(zone).time().replace(tzinfo=None),
            end.astimezone(zone).time().replace(tzinfo=None),
            org,
        ),
    )


def _night_now(conn: PgConnection, org: UUID) -> datetime:
    """The organization's window from one hour ago to two hours ahead (local clock): «now»
    is the night. Returns the window end, computed here, not by the production helper."""

    now = _db_now(conn).replace(second=0, microsecond=0)
    end = now + timedelta(hours=2)
    _set_window(conn, org, now - timedelta(hours=1), end)
    return end


def _window_over(conn: PgConnection, org: UUID) -> None:
    """07:00 came: the window ended a minute ago."""

    now = _db_now(conn).replace(second=0, microsecond=0)
    _set_window(conn, org, now - timedelta(hours=3), now - timedelta(minutes=1))


def _recovery(sessions: SessionFactory) -> PostgresReleasedSlotRecovery:
    return PostgresReleasedSlotRecovery(
        sessions,
        capacity=PostgresSlotOfferCapacity(),
        notification=PostgresSlotOfferNotificationIntent(),
    )


def _commands(sessions: SessionFactory) -> PostgresSlotOfferCommands:
    return PostgresSlotOfferCommands(
        sessions,
        capacity=PostgresSlotOfferCapacity(),
        notification=PostgresSlotOfferNotificationIntent(),
    )


async def _release(
    conn: PgConnection, sessions: SessionFactory, fixture: LifecycleFixture
) -> tuple[Any, Any]:
    await decline_attendance(
        PostgresAttendanceCommands(sessions),
        organization_id=fixture.organization_id,
        principal_id=fixture.principal_id,
        reservation_id=fixture.reservation_id,
        source_key="test:decline",
        idempotency_key=f"decline-{uuid4().hex}",
        expected_revision=1,
        allow_subject_override=True,
    )
    released = await PostgresReservationLifecycleReader(sessions).get_released_slot(
        fixture.organization_id, fixture.reservation_id, event_type="reservation.cancelled.v1"
    )
    assert released is not None
    recovered = await _recovery(sessions).recover_released_slot(
        released, source_event_id=uuid4(), principal_id=fixture.principal_id
    )
    assert recovered is not None
    return recovered


def _offers_and_notices(conn: PgConnection, org: UUID) -> tuple[int, int, int]:
    row = conn.execute(
        "SELECT (SELECT count(*) FROM request_engine.slot_offers WHERE organization_id = %s), "
        "(SELECT count(*) FROM request_engine.communication_tasks WHERE organization_id = %s "
        " AND purpose = 'slot_offer_available'), "
        "(SELECT count(*) FROM request_engine.capacity_holds WHERE organization_id = %s "
        " AND status = 'active')",
        (org, org, org),
    ).fetchone()
    assert row is not None
    return cast(tuple[int, int, int], tuple(row))


def _opportunity_status(conn: PgConnection, opportunity_id: UUID) -> str:
    row = conn.execute(
        "SELECT status FROM request_engine.slot_opportunities WHERE id = %s", (opportunity_id,)
    ).fetchone()
    assert row is not None
    return cast(str, row[0])


def _deferred(conn: PgConnection, org: UUID) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT id, execute_at, payload FROM request_engine.scheduled_actions "
            "WHERE organization_id = %s AND action_type = %s AND status = 'pending'",
            (org, DEFERRED),
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_time_freed_at_night_is_offered_at_window_end_not_before(
    admin_conn: PgConnection,
    session_factory: SessionFactory,
    worker_session_factory: SessionFactory,
) -> None:
    fixture = _fixture(
        admin_conn,
        policy=POLICY,
        start_at=_slot_start(admin_conn, *SIX_HOURS),
        add_waitlist=True,
    )
    org = fixture.organization_id
    window_end = _night_now(admin_conn, org)

    opportunity, offer = await _release(admin_conn, session_factory, fixture)

    # Nothing reaches the patient (or holds the time) while it is night.
    assert offer is None
    assert _offers_and_notices(admin_conn, org) == (0, 0, 0)
    deferred = _deferred(admin_conn, org)
    assert len(deferred) == 1
    action_id, execute_at, payload = deferred[0]
    # Released after the window end within the 45-minute anti-ban spread.
    assert window_end <= execute_at <= window_end + SPREAD
    assert payload["slot_opportunity_id"] == str(opportunity.id)
    assert payload["offer_window_seconds"] == 30 * 60
    assert admin_conn.execute(
        "SELECT status, minimum_lead_minutes FROM request_engine.slot_opportunities WHERE id = %s",
        (opportunity.id,),
    ).fetchone() == ("open", 120)

    # 07:00: the window is over and the action is due; the real claim + handler issue it.
    _window_over(admin_conn, org)
    admin_conn.execute(
        "UPDATE request_engine.scheduled_actions SET execute_at = clock_timestamp(), "
        "next_attempt_at = clock_timestamp() WHERE id = %s",
        (action_id,),
    )
    leases = await PostgresScheduledActionWorker(worker_session_factory).claim(limit=50)
    lease = next(item for item in leases if item.id == action_id)
    handler = SlotOfferExpiryScheduledHandler(_commands(session_factory))
    issued = await handler.handle_offer_after_quiet_hours(lease)

    assert issued is not None
    assert issued.slot_opportunity_id == opportunity.id
    assert _offers_and_notices(admin_conn, org) == (1, 1, 1)
    window = admin_conn.execute(
        "SELECT expires_at - created_at FROM request_engine.slot_offers WHERE id = %s",
        (issued.id,),
    ).fetchone()
    assert window is not None
    # 30 minutes from the instant the handler read the clock (the row is written a moment
    # later in the same transaction).
    assert timedelta(minutes=29, seconds=50) <= window[0] <= timedelta(minutes=30)
    context = admin_conn.execute(
        "SELECT render_context FROM request_engine.communication_tasks "
        "WHERE source_id = %s AND purpose = 'slot_offer_available'",
        (issued.id,),
    ).fetchone()
    assert context is not None and context[0]["timezone"] == SD
    # A replay of the same lease issues nothing new.
    again = await handler.handle_offer_after_quiet_hours(lease)
    assert again is not None and again.id == issued.id
    assert _offers_and_notices(admin_conn, org) == (1, 1, 1)


@pytest.mark.asyncio
async def test_time_too_close_after_the_window_is_never_offered(
    admin_conn: PgConnection, session_factory: SessionFactory
) -> None:
    """Window end + 30 minutes + the 2-hour lead passes the start: nothing is planned."""

    fixture = _fixture(
        admin_conn,
        policy=POLICY,
        # More than the 2-hour lead away now, but less than 2 h 30 min after 07:00.
        start_at=_slot_start(admin_conn, *THREE_HOURS),
        add_waitlist=True,
    )
    org = fixture.organization_id
    _night_now(admin_conn, org)

    opportunity, offer = await _release(admin_conn, session_factory, fixture)

    assert opportunity is not None and offer is None
    assert _offers_and_notices(admin_conn, org) == (0, 0, 0)
    assert _deferred(admin_conn, org) == []
    # Nobody will ever be offered it: closed, not left open forever.
    assert _opportunity_status(admin_conn, opportunity.id) == "expired"
    closed = admin_conn.execute(
        "SELECT payload FROM request_engine.outbox_messages WHERE aggregate_id = %s "
        "AND event_type = 'waitlist.slot_opportunity_closed.v1'",
        (opportunity.id,),
    ).fetchone()
    assert closed is not None and closed[0]["reason"] == "quiet_hours"


@pytest.mark.asyncio
async def test_decline_at_night_does_not_offer_the_next_patient_until_morning(
    admin_conn: PgConnection, session_factory: SessionFactory
) -> None:
    fixture = _fixture(
        admin_conn,
        policy=POLICY,
        start_at=_slot_start(admin_conn, *SIX_HOURS),
        add_waitlist=True,
    )
    org = fixture.organization_id
    second = admin_conn.execute(
        "INSERT INTO request_engine.parties (organization_id, party_kind, display_name) "
        "VALUES (%s, 'person', 'Second') RETURNING id",
        (org,),
    ).fetchone()
    assert second is not None
    admin_conn.execute(
        "INSERT INTO request_engine.waitlist_entries (organization_id, offering_id, "
        "subject_party_id, location_id) VALUES (%s, %s, %s, %s)",
        (org, fixture.offering_id, second[0], fixture.location_id),
    )
    # Daytime: the first candidate gets the offer at once.
    opportunity, first = await _release(admin_conn, session_factory, fixture)
    assert first is not None
    assert _offers_and_notices(admin_conn, org) == (1, 1, 1)

    window_end = _night_now(admin_conn, org)
    result = await decline_slot_offer(
        _commands(session_factory),
        DeclineSlotOfferCommand(
            organization_id=org,
            principal_id=fixture.principal_id,
            slot_offer_id=first.id,
            expected_revision=first.revision,
            idempotency_key=f"decline-{uuid4().hex}",
            allow_subject_override=True,
        ),
    )

    assert result.next_offer is None
    # Only the declined offer exists; no hold or notice for the second patient tonight.
    assert _offers_and_notices(admin_conn, org) == (1, 1, 0)
    deferred = _deferred(admin_conn, org)
    assert [payload["slot_opportunity_id"] for _, _, payload in deferred] == [str(opportunity.id)]
    assert window_end <= deferred[0][1] <= window_end + SPREAD


# --- Round-2 audit (2026-12-01) ---------------------------------------------------------


def _second_candidate(conn: PgConnection, fixture: LifecycleFixture) -> UUID:
    party = conn.execute(
        "INSERT INTO request_engine.parties (organization_id, party_kind, display_name) "
        "VALUES (%s, 'person', 'Second') RETURNING id",
        (fixture.organization_id,),
    ).fetchone()
    assert party is not None
    entry = conn.execute(
        "INSERT INTO request_engine.waitlist_entries (organization_id, offering_id, "
        "subject_party_id, location_id) VALUES (%s, %s, %s, %s) RETURNING id",
        (fixture.organization_id, fixture.offering_id, party[0], fixture.location_id),
    ).fetchone()
    assert entry is not None
    return cast(UUID, entry[0])


async def _claim_deferred(
    conn: PgConnection, worker_sessions: SessionFactory, org: UUID
) -> ScheduledActionLease:
    """07:00 came for this action: make it due (time travel of a precondition) and claim it
    through the real fenced scheduler claim."""

    ((action_id, _, _),) = _deferred(conn, org)
    conn.execute(
        "UPDATE request_engine.scheduled_actions SET execute_at = clock_timestamp(), "
        "next_attempt_at = clock_timestamp() WHERE id = %s",
        (action_id,),
    )
    leases = await PostgresScheduledActionWorker(worker_sessions).claim(limit=50)
    return next(item for item in leases if item.id == action_id)


@pytest.mark.asyncio
async def test_no_offer_just_before_the_window_starts(
    admin_conn: PgConnection, session_factory: SessionFactory
) -> None:
    """20:59: an offer issued now would be dispatched inside the window and dropped while
    its hold stayed alive. Defect: only ``now`` checked, not ``now + margin``."""

    fixture = _fixture(
        admin_conn,
        policy=POLICY,
        start_at=_slot_start(admin_conn, *SIX_HOURS),
        add_waitlist=True,
    )
    org = fixture.organization_id
    now = _db_now(admin_conn).replace(second=0, microsecond=0)
    window_start, window_end = now + timedelta(minutes=2), now + timedelta(hours=2)
    _set_window(admin_conn, org, window_start, window_end)

    _opportunity, offer = await _release(admin_conn, session_factory, fixture)

    assert offer is None
    assert _offers_and_notices(admin_conn, org) == (0, 0, 0)
    ((_, execute_at, _),) = _deferred(admin_conn, org)
    assert window_end <= execute_at <= window_end + SPREAD


@pytest.mark.asyncio
async def test_deferred_offer_with_a_lost_lease_writes_nothing(
    admin_conn: PgConnection,
    session_factory: SessionFactory,
    worker_session_factory: SessionFactory,
) -> None:
    fixture = _fixture(
        admin_conn,
        policy=POLICY,
        start_at=_slot_start(admin_conn, *SIX_HOURS),
        add_waitlist=True,
    )
    org = fixture.organization_id
    _night_now(admin_conn, org)
    await _release(admin_conn, session_factory, fixture)
    _window_over(admin_conn, org)
    lease = await _claim_deferred(admin_conn, worker_session_factory, org)
    stale = replace(lease, claim_token=uuid4())

    with pytest.raises(LeaseLostWorkError):
        await SlotOfferExpiryScheduledHandler(
            _commands(session_factory)
        ).handle_offer_after_quiet_hours(stale)
    assert _offers_and_notices(admin_conn, org) == (0, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("overnight", ["opportunity_closed", "slot_booked"])
async def test_deferred_offer_does_nothing_when_the_time_is_gone(
    admin_conn: PgConnection,
    session_factory: SessionFactory,
    worker_session_factory: SessionFactory,
    overnight: str,
) -> None:
    """Overnight the time was closed, or somebody booked it: at 07:00 nobody is offered
    it. Defects: an offer for a closed opportunity, or a hold over a booked time."""

    fixture = _fixture(
        admin_conn,
        policy=POLICY,
        start_at=_slot_start(admin_conn, *SIX_HOURS),
        add_waitlist=True,
    )
    org = fixture.organization_id
    _night_now(admin_conn, org)
    opportunity, _ = await _release(admin_conn, session_factory, fixture)
    if overnight == "opportunity_closed":
        admin_conn.execute(
            "UPDATE request_engine.slot_opportunities SET status = 'closed', "
            "revision = revision + 1 WHERE id = %s",
            (opportunity.id,),
        )
    else:
        requirement = admin_conn.execute(
            "SELECT id FROM request_engine.offering_resource_requirements "
            "WHERE offering_version_id = %s",
            (fixture.offering_version_id,),
        ).fetchone()
        assert requirement is not None
        with admin_conn.transaction():
            booked = admin_conn.execute(
                "INSERT INTO request_engine.reservations (organization_id, "
                "offering_version_id, subject_party_id, location_id, during, "
                "booking_policy_snapshot) VALUES (%s, %s, %s, %s, tstzrange(%s, %s, '[)'), "
                "'{\"slot_step_minutes\": 15}'::jsonb) RETURNING id",
                (
                    org,
                    fixture.offering_version_id,
                    fixture.subject_id,
                    fixture.location_id,
                    fixture.start_at,
                    fixture.end_at,
                ),
            ).fetchone()
            assert booked is not None
            admin_conn.execute(
                "INSERT INTO request_engine.capacity_claims (organization_id, resource_id, "
                "requirement_id, reservation_id, during, quantity) VALUES "
                "(%s, %s, %s, %s, tstzrange(%s, %s, '[)'), 1)",
                (
                    org,
                    fixture.resource_id,
                    requirement[0],
                    booked[0],
                    fixture.start_at,
                    fixture.end_at,
                ),
            )
    _window_over(admin_conn, org)
    lease = await _claim_deferred(admin_conn, worker_session_factory, org)

    issued = await SlotOfferExpiryScheduledHandler(
        _commands(session_factory)
    ).handle_offer_after_quiet_hours(lease)

    assert issued is None
    assert _offers_and_notices(admin_conn, org) == (0, 0, 0)
    assert _opportunity_status(admin_conn, opportunity.id) == "closed"


@pytest.mark.asyncio
async def test_expiry_at_night_defers_the_next_candidate(
    admin_conn: PgConnection, session_factory: SessionFactory
) -> None:
    """An offer whose window ends at night (not only a decline) leaves the next patient
    for the morning."""

    fixture = _fixture(
        admin_conn,
        policy=POLICY,
        start_at=_slot_start(admin_conn, *SIX_HOURS),
        add_waitlist=True,
    )
    org = fixture.organization_id
    _second_candidate(admin_conn, fixture)
    await decline_attendance(
        PostgresAttendanceCommands(session_factory),
        organization_id=org,
        principal_id=fixture.principal_id,
        reservation_id=fixture.reservation_id,
        source_key="test:decline",
        idempotency_key=f"decline-{uuid4().hex}",
        expected_revision=1,
        allow_subject_override=True,
    )
    opportunity = await create_slot_opportunity(
        PostgresWaitlistCommands(session_factory),
        CreateSlotOpportunityCommand(
            organization_id=org,
            principal_id=fixture.principal_id,
            offering_version_id=fixture.offering_version_id,
            source_event_id=uuid4(),
            start_at=fixture.start_at,
            end_at=fixture.end_at,
            idempotency_key=f"opportunity-{uuid4().hex}",
            location_id=fixture.location_id,
            minimum_lead_minutes=120,
        ),
    )
    commands = _commands(session_factory)
    # Daytime: a 3-second offer (short so the proof can let it lapse).
    first = await offer_next_waitlist_candidate(
        commands,
        OfferNextWaitlistCandidateCommand(
            organization_id=org,
            principal_id=fixture.principal_id,
            slot_opportunity_id=opportunity.id,
            offer_expires_at=_db_now(admin_conn) + timedelta(seconds=3),
            idempotency_key=f"offer-{uuid4().hex}",
        ),
    )
    assert first is not None
    window_end = _night_now(admin_conn, org)
    await asyncio.sleep(3.5)  # the offer's own expiry instant passes (not a race)

    result = await expire_slot_offer(
        commands,
        ExpireSlotOfferCommand(
            organization_id=org,
            principal_id=fixture.principal_id,
            slot_offer_id=first.id,
            expected_revision=first.revision,
            idempotency_key=f"expire-{uuid4().hex}",
        ),
    )

    assert result.next_offer is None
    assert _offers_and_notices(admin_conn, org) == (1, 1, 0)
    ((_, execute_at, payload),) = _deferred(admin_conn, org)
    assert payload["slot_opportunity_id"] == str(opportunity.id)
    assert window_end <= execute_at <= window_end + SPREAD


@pytest.mark.asyncio
async def test_offer_whose_notice_was_dropped_at_night_is_withdrawn_and_kept_for_him(
    admin_conn: PgConnection,
    session_factory: SessionFactory,
    worker_session_factory: SessionFactory,
) -> None:
    """Issued at 20:59, dispatched late inside the window: Communications drops the notice
    (``expire``). Defects: the hold alive 30 minutes for an offer nobody saw; the next
    patient offered at night; the unseen candidate losing his first place."""

    fixture = _fixture(
        admin_conn,
        policy=POLICY,
        start_at=_slot_start(admin_conn, *SIX_HOURS),
        add_waitlist=True,
    )
    org = fixture.organization_id
    _second_candidate(admin_conn, fixture)
    _opportunity, first = await _release(admin_conn, session_factory, fixture)
    assert first is not None
    task = admin_conn.execute(
        "SELECT id FROM request_engine.communication_tasks WHERE source_id = %s "
        "AND purpose = 'slot_offer_available'",
        (first.id,),
    ).fetchone()
    assert task is not None

    _night_now(admin_conn, org)
    async with tenant_transaction(session_factory, org) as session:
        work = await prepare_dispatch(
            session,
            organization_id=org,
            communication_task_id=cast(UUID, task[0]),
            configured_provider_keys=("provider-a",),
        )
    assert work.skip_reason == "quiet_hours_expired"
    fact = admin_conn.execute(
        "SELECT id, payload FROM request_engine.outbox_messages WHERE aggregate_id = %s "
        "AND event_type = 'communication.notice_dropped_in_quiet_hours.v1'",
        (task[0],),
    ).fetchone()
    assert fact is not None
    event = OutboxEvent(
        id=cast(UUID, fact[0]),
        organization_id=org,
        event_type="communication.notice_dropped_in_quiet_hours.v1",
        schema_version=1,
        aggregate_kind="CommunicationTask",
        aggregate_id=cast(UUID, task[0]),
        payload=cast(dict[str, object], fact[1]),
    )
    dropped = SlotOfferNoticeDroppedHandler(
        _commands(session_factory), worker_principal_id=fixture.principal_id
    )
    await dropped.handle(event)
    await dropped.handle(event)  # an Outbox retry changes nothing

    status = admin_conn.execute(
        "SELECT status FROM request_engine.slot_offers WHERE id = %s", (first.id,)
    ).fetchone()
    assert status == ("cancelled",)
    assert _offers_and_notices(admin_conn, org)[2] == 0  # the hold is released now
    assert len(_deferred(admin_conn, org)) == 1

    # 07:00 (+ spread): the patient who never saw it is offered it again, first.
    _window_over(admin_conn, org)
    lease = await _claim_deferred(admin_conn, worker_session_factory, org)
    again = await SlotOfferExpiryScheduledHandler(
        _commands(session_factory)
    ).handle_offer_after_quiet_hours(lease)
    assert again is not None and again.waitlist_entry_id == first.waitlist_entry_id


# --- Round-3 audit (2026-12-01) ---------------------------------------------------------


class _Provider:
    """The external WhatsApp provider boundary (excluded from scope): records sends."""

    def __init__(self) -> None:
        self.sent: list[ProviderSendRequest] = []

    async def send(self, request: ProviderSendRequest) -> ProviderDeliveryResult:
        self.sent.append(request)
        return ProviderDeliveryResult(
            status=ProviderDeliveryStatus.DELIVERED, provider_message_id=f"m-{len(self.sent)}"
        )

    async def lookup(self, request: ProviderLookupRequest) -> ProviderDeliveryResult:
        raise AssertionError("unexpected lookup")


def _whatsapp(conn: PgConnection, fixture: LifecycleFixture) -> None:
    conn.execute(
        "INSERT INTO request_engine.party_contact_points (organization_id, party_id, channel, "
        "normalized_value, verified, active) VALUES (%s, %s, 'whatsapp', %s, true, true)",
        (fixture.organization_id, fixture.waitlist_subject_id, f"+1809{uuid4().int % 10**7:07d}"),
    )


async def _run_offer_dispatch(
    conn: PgConnection,
    sessions: SessionFactory,
    worker_sessions: SessionFactory,
    offer_id: UUID,
    provider: _Provider,
) -> None:
    """Claim the offer notice's own dispatch_task through the real scheduler claim and run
    it through the production delivery handler (what the worker router calls)."""

    task = conn.execute(
        "SELECT id FROM request_engine.communication_tasks WHERE source_id = %s "
        "AND purpose = 'slot_offer_available'",
        (offer_id,),
    ).fetchone()
    assert task is not None
    scheduler = PostgresScheduledActionWorker(worker_sessions)
    leases = await scheduler.claim(limit=50)
    lease = next(
        item
        for item in leases
        if item.action_type == "dispatch_task" and item.subject_id == task[0]
    )
    await CommunicationDeliveryScheduledHandler(sessions, scheduler, {"fake": provider}).handle(
        lease
    )


@pytest.mark.asyncio
async def test_released_time_reaches_the_patient_through_the_worker(
    admin_conn: PgConnection,
    session_factory: SessionFactory,
    worker_session_factory: SessionFactory,
) -> None:
    """Defect (round 3, HIGH): the offer notice was never scheduled for dispatch, so the
    time was held 30 minutes and nobody got the WhatsApp."""

    fixture = _fixture(
        admin_conn,
        policy=POLICY,
        start_at=_slot_start(admin_conn, *SIX_HOURS),
        add_waitlist=True,
    )
    _whatsapp(admin_conn, fixture)
    _opportunity, offer = await _release(admin_conn, session_factory, fixture)
    assert offer is not None
    provider = _Provider()

    await _run_offer_dispatch(
        admin_conn, session_factory, worker_session_factory, offer.id, provider
    )

    assert len(provider.sent) == 1
    delivered = admin_conn.execute(
        "SELECT d.status, d.channel FROM request_engine.communication_deliveries d "
        "JOIN request_engine.communication_tasks t ON t.id = d.communication_task_id "
        "WHERE t.source_id = %s",
        (offer.id,),
    ).fetchall()
    assert [tuple(row) for row in delivered] == [("delivered", "whatsapp")]


@pytest.mark.asyncio
async def test_late_dispatch_at_night_drops_through_the_worker_and_tells_queue(
    admin_conn: PgConnection,
    session_factory: SessionFactory,
    worker_session_factory: SessionFactory,
) -> None:
    """The same production path inside the window: nothing sent, the drop fact written
    for Queue to withdraw the offer."""

    fixture = _fixture(
        admin_conn,
        policy=POLICY,
        start_at=_slot_start(admin_conn, *SIX_HOURS),
        add_waitlist=True,
    )
    _whatsapp(admin_conn, fixture)
    _opportunity, offer = await _release(admin_conn, session_factory, fixture)
    assert offer is not None
    _night_now(admin_conn, fixture.organization_id)
    provider = _Provider()

    await _run_offer_dispatch(
        admin_conn, session_factory, worker_session_factory, offer.id, provider
    )

    assert provider.sent == []
    assert admin_conn.execute(
        "SELECT count(*) FROM request_engine.outbox_messages o "
        "JOIN request_engine.communication_tasks t ON t.id = o.aggregate_id "
        "WHERE t.source_id = %s "
        "AND o.event_type = 'communication.notice_dropped_in_quiet_hours.v1'",
        (offer.id,),
    ).fetchone() == (1,)


@pytest.mark.asyncio
async def test_late_worker_closes_the_time_instead_of_a_useless_offer(
    admin_conn: PgConnection,
    session_factory: SessionFactory,
    worker_session_factory: SessionFactory,
) -> None:
    """The deferred action runs when the rule checked at deferral no longer holds (here
    the stored lead now reaches past ``now``, as a worker hours late would see it). Defect:
    an offer the patient cannot answer in time."""

    fixture = _fixture(
        admin_conn,
        policy=POLICY,
        start_at=_slot_start(admin_conn, *SIX_HOURS),
        add_waitlist=True,
    )
    org = fixture.organization_id
    _night_now(admin_conn, org)
    opportunity, _ = await _release(admin_conn, session_factory, fixture)
    _window_over(admin_conn, org)
    admin_conn.execute(
        "UPDATE request_engine.slot_opportunities SET minimum_lead_minutes = 600 WHERE id = %s",
        (opportunity.id,),
    )
    lease = await _claim_deferred(admin_conn, worker_session_factory, org)

    issued = await SlotOfferExpiryScheduledHandler(
        _commands(session_factory)
    ).handle_offer_after_quiet_hours(lease)

    assert issued is None
    assert _offers_and_notices(admin_conn, org) == (0, 0, 0)
    assert _opportunity_status(admin_conn, opportunity.id) == "expired"
