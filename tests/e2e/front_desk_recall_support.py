from datetime import UTC, datetime, time, timedelta
from typing import TypedDict, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from httpx import AsyncClient

from request_engine.platform.security.context import ActorContext

from .operational_support import PgConnection
from .reservation_day_support import move_reservation_to_later_today
from .tenant_sandbox import ALL_PUBLIC_CAPABILITIES, TenantSandbox, auth, first_slot

# ``seed_tenant_sandbox`` creates its location in this timezone.
SANDBOX_TIMEZONE = "America/Santo_Domingo"

FRONT_DESK_CAPABILITIES = frozenset(
    {
        "appointments.day_board",
        "queue.check_in",
        "queue.staff_read",
        "queue.recall_hold",
        "queue.release_recall_hold",
    }
)


class BookedReservationPayload(TypedDict):
    id: str


class CheckedInEntryPayload(TypedDict):
    id: str
    revision: int


class RecallHoldPayload(TypedDict):
    id: str


class TriageResultPayload(TypedDict):
    revision: int
    hold: RecallHoldPayload | None


class StaffRecallPayload(TypedDict):
    recall_eligible: bool
    recall_hold_id: str | None


class DayBoardPayload(TypedDict):
    reservation_id: str
    active_queue_entry_count: int
    queue_entry_id: str | None
    queue_entry_status: str | None
    recall_eligible: bool | None
    recall_hold_id: str | None


def front_desk_actor(sandbox: TenantSandbox) -> ActorContext:
    return ActorContext(
        sandbox.organization_id,
        sandbox.principal_id,
        ALL_PUBLIC_CAPABILITIES | FRONT_DESK_CAPABILITIES,
    )


async def book_and_check_in(
    client: AsyncClient,
    sandbox: TenantSandbox,
    conn: PgConnection,
) -> tuple[BookedReservationPayload, CheckedInEntryPayload]:
    """Book through the API, put the appointment later today and check it in (the queue
    admits an appointment only on its own day). Read its day board with ``today_params``."""

    slot = await first_slot(client, sandbox)
    booked = await client.post(
        "/v1/appointments",
        json={"option_id": slot["option_id"], "subject_party_id": str(sandbox.party_id)},
        headers=auth(sandbox, idempotency_key=f"book-{uuid4().hex}"),
    )
    assert booked.status_code == 201, booked.text
    reservation = cast(BookedReservationPayload, booked.json())
    move_reservation_to_later_today(conn, reservation["id"])
    checked_in = await client.post(
        f"/v1/queues/{sandbox.queue_id}/check-in",
        json={"subject_party_id": str(sandbox.party_id), "reservation_id": reservation["id"]},
        headers=auth(sandbox, idempotency_key=f"check-in-{uuid4().hex}"),
    )
    assert checked_in.status_code == 201, checked_in.text
    return reservation, cast(CheckedInEntryPayload, checked_in.json())


def today_params(sandbox: TenantSandbox) -> dict[str, str]:
    """Today's day-board window in the sandbox location's timezone."""

    zone = ZoneInfo(SANDBOX_TIMEZONE)
    start = datetime.combine(datetime.now(zone).date(), time.min, zone)
    return {
        "window_start": start.isoformat(),
        "window_end": (start + timedelta(days=1)).isoformat(),
        "location_id": str(sandbox.location_id),
    }


def day_params(sandbox: TenantSandbox) -> dict[str, str]:
    return {
        "window_start": datetime(2030, 1, 7, 0, 0, tzinfo=UTC).isoformat(),
        "window_end": datetime(2030, 1, 8, 0, 0, tzinfo=UTC).isoformat(),
        "location_id": str(sandbox.location_id),
    }
