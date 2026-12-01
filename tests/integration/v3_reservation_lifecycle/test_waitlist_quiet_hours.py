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

from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest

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
from request_engine.modules.communications.adapters.db.slot_offer_intent import (
    PostgresSlotOfferNotificationIntent,
)
from request_engine.modules.queue.adapters.db.released_slot_recovery import (
    PostgresReleasedSlotRecovery,
)
from request_engine.modules.queue.adapters.db.slot_offer_commands import PostgresSlotOfferCommands
from request_engine.modules.queue.adapters.worker.slot_offer_expiry import (
    SlotOfferExpiryScheduledHandler,
)
from request_engine.modules.queue.application.commands.decline_slot_offer import (
    DeclineSlotOfferCommand,
    decline_slot_offer,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.scheduling.postgres import PostgresScheduledActionWorker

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
POLICY: dict[str, object] = {
    "attendance": {"decline_action": "cancel"},
    "slot_recovery": {"enabled": True, "minimum_lead_minutes": 120},
}


def _db_now(conn: PgConnection) -> datetime:
    row = conn.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    return cast(datetime, row[0])


def _slot_start(conn: PgConnection, ahead: timedelta) -> datetime:
    now = _db_now(conn).astimezone(UTC).replace(second=0, microsecond=0)
    aligned = now + ahead
    return aligned + timedelta(minutes=(-aligned.minute) % 15)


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
        start_at=_slot_start(admin_conn, timedelta(hours=6)),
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
    assert execute_at == window_end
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
        start_at=_slot_start(admin_conn, timedelta(hours=3)),
        add_waitlist=True,
    )
    org = fixture.organization_id
    _night_now(admin_conn, org)

    opportunity, offer = await _release(admin_conn, session_factory, fixture)

    assert opportunity is not None and offer is None
    assert _offers_and_notices(admin_conn, org) == (0, 0, 0)
    assert _deferred(admin_conn, org) == []


@pytest.mark.asyncio
async def test_decline_at_night_does_not_offer_the_next_patient_until_morning(
    admin_conn: PgConnection, session_factory: SessionFactory
) -> None:
    fixture = _fixture(
        admin_conn,
        policy=POLICY,
        start_at=_slot_start(admin_conn, timedelta(hours=6)),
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
    assert [
        (execute_at, payload["slot_opportunity_id"]) for _, execute_at, payload in deferred
    ] == [(window_end, str(opportunity.id))]
