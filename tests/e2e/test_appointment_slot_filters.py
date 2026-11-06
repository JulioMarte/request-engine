"""Weekday and local-time filters on ``appointments_find_slots``.

Protected guarantee: INV-SLOT-FILTER-001.

Plausible defects that must turn this red:

* the filter applied after ``limit`` (a busy calendar would then return fewer or no
  matching slots although later matching slots exist);
* weekdays or times evaluated in UTC instead of the location timezone
  (America/Santo_Domingo is UTC-4: 08:00 local is 12:00 UTC);
* ``local_time_to`` treated as inclusive, ``local_time_from`` as exclusive, or the
  comma-separated weekday form ignored;
* earliest-first order lost, or invalid filters silently ignored.

Execution boundary: the real application over ASGI with the least-privilege runtime
role on PostgreSQL 18. The calendar is filled through real ``appointments_book``
calls; availability rows for the other weekdays are inserted as preconditions with
the admin connection. The expected slot list is written out independently from the
schedule (30-minute slots), not computed with the production filter.
"""

from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient

from request_engine.platform.db.session import SessionFactory

from .operational_support import PgConnection
from .tenant_sandbox import TenantSandbox, auth, client_for, seed_tenant_sandbox

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
]

FIRST_TUESDAY = datetime(2030, 1, 8, 12, 0, tzinfo=UTC)  # 08:00 in Santo Domingo
BUSY_WEEKS = 6


def _open_weekdays(conn: PgConnection, sandbox: TenantSandbox) -> None:
    """Tuesday..Friday 08:00-17:00 local, on top of the sandbox's Monday 09:00-12:00."""

    assignment = conn.execute(
        "SELECT id FROM request_engine.resource_location_assignments WHERE resource_id = %s",
        (sandbox.resource_id,),
    ).fetchone()
    assert assignment is not None
    for weekday in (1, 2, 3, 4):
        conn.execute(
            "INSERT INTO request_engine.location_operational_hours (organization_id, "
            "location_id, weekday, local_start, local_end) VALUES (%s, %s, %s, '08:00', '17:00')",
            (sandbox.organization_id, sandbox.location_id, weekday),
        )
        conn.execute(
            "INSERT INTO request_engine.resource_location_availability (organization_id, "
            "resource_location_assignment_id, weekday, local_start, local_end) "
            "VALUES (%s, %s, %s, '08:00', '17:00')",
            (sandbox.organization_id, assignment[0], weekday),
        )


async def _slots(
    client: AsyncClient,
    sandbox: TenantSandbox,
    start: datetime,
    end: datetime,
    *extra: tuple[str, str],
    limit: int = 50,
) -> Any:
    return await client.get(
        "/v1/appointments/slots",
        params=[
            ("offering_version_id", str(sandbox.offering_version_id)),
            ("location_id", str(sandbox.location_id)),
            ("window_start", start.isoformat()),
            ("window_end", end.isoformat()),
            ("limit", str(limit)),
            *extra,
        ],
        headers=auth(sandbox),
    )


def _starts(response: Any) -> list[datetime]:
    assert response.status_code == 200, response.text
    return [datetime.fromisoformat(cast(str, slot["start_at"])) for slot in response.json()]


@pytest.mark.asyncio
async def test_busy_calendar_returns_only_tuesday_mornings_counted_before_the_limit(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox = seed_tenant_sandbox(e2e_admin_conn, "slot-filters")
    _open_weekdays(e2e_admin_conn, sandbox)
    async with client_for(e2e_session_factory, sandbox) as client:
        # Precondition: every Tuesday morning of the next six weeks is booked.
        for week in range(BUSY_WEEKS):
            morning = FIRST_TUESDAY + timedelta(weeks=week)
            options = (await _slots(client, sandbox, morning, morning + timedelta(hours=4))).json()
            assert len(options) == 8, options
            for option in options:
                booked = await client.post(
                    "/v1/appointments",
                    json={
                        "option_id": option["option_id"],
                        "subject_party_id": str(sandbox.party_id),
                    },
                    headers=auth(sandbox, idempotency_key=f"fill-{uuid4().hex}"),
                )
                assert booked.status_code in (200, 201), booked.text
        reservations = e2e_admin_conn.execute(
            "SELECT count(*) FROM request_engine.reservations WHERE organization_id = %s "
            "AND status = 'confirmed'",
            (sandbox.organization_id,),
        ).fetchone()
        assert reservations == (BUSY_WEEKS * 8,)

        window_start = datetime(2030, 1, 7, tzinfo=UTC)
        window_end = window_start + timedelta(days=91)
        # Without filters the earliest options are Monday 09:00 and Tuesday afternoon.
        unfiltered = _starts(await _slots(client, sandbox, window_start, window_end, limit=10))
        assert unfiltered[0] == datetime(2030, 1, 7, 13, 0, tzinfo=UTC)
        assert not any(start.weekday() == 1 and start.hour < 16 for start in unfiltered)

        filtered = _starts(
            await _slots(
                client,
                sandbox,
                window_start,
                window_end,
                ("weekdays", "2"),
                ("local_time_from", "08:00"),
                ("local_time_to", "12:00"),
                limit=10,
            )
        )
        first_free = FIRST_TUESDAY + timedelta(weeks=BUSY_WEEKS)  # 2030-02-19 08:00 local
        expected = [first_free + timedelta(minutes=30 * i) for i in range(8)] + [
            first_free + timedelta(weeks=1),
            first_free + timedelta(weeks=1, minutes=30),
        ]
        assert filtered == expected

        # Comma form, two weekdays, exclusive upper bound (15:00 local is not returned).
        afternoons = _starts(
            await _slots(
                client,
                sandbox,
                window_start,
                window_end,
                ("weekdays", "2,4"),
                ("local_time_from", "14:00"),
                ("local_time_to", "15:00"),
                limit=4,
            )
        )
        assert afternoons == [
            datetime(2030, 1, 8, 18, 0, tzinfo=UTC),
            datetime(2030, 1, 8, 18, 30, tzinfo=UTC),
            datetime(2030, 1, 10, 18, 0, tzinfo=UTC),
            datetime(2030, 1, 10, 18, 30, tzinfo=UTC),
        ]
        # The local-time bound alone, in the location timezone (not UTC).
        late = _starts(
            await _slots(
                client,
                sandbox,
                window_start,
                window_end,
                ("local_time_from", "16:30"),
                limit=2,
            )
        )
        assert late == [
            datetime(2030, 1, 8, 20, 30, tzinfo=UTC),
            datetime(2030, 1, 9, 20, 30, tzinfo=UTC),
        ]

        for bad in (
            (("weekdays", "8"),),
            (("weekdays", "martes"),),
            (("local_time_from", "12:00"), ("local_time_to", "08:00")),
            (("local_time_from", "8:00"),),
        ):
            rejected = await _slots(client, sandbox, window_start, window_end, *bad)
            assert rejected.status_code == 422, (bad, rejected.text)

    assert UUID(str(sandbox.party_id))
