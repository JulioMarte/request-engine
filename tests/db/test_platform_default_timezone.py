"""One platform fallback clock in PostgreSQL and Python (round-3 audit 2026-12-01).

Protected: when neither the queue's Location nor the organization names a timezone, the
queue's service day is judged in the platform default (``America/Santo_Domingo``), the
same clock Booking, Communications and the waitlist offers use. Defect: the SQL helper
still falling back to UTC (a «no vino» or a turn judged on another day near midnight).
"""

from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from psycopg import Connection

from request_engine.platform.default_timezone import PLATFORM_DEFAULT_TIMEZONE

pytestmark = [pytest.mark.postgres, pytest.mark.invariant]

PgConnection = Connection[Any]


def _id(conn: PgConnection, sql: str, params: tuple[object, ...]) -> UUID:
    row = conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
    assert row is not None
    return cast(UUID, row[0])


def test_queue_without_any_timezone_uses_the_platform_default(admin_conn: PgConnection) -> None:
    suffix = uuid4().hex
    org = _id(
        admin_conn,
        "INSERT INTO request_engine.organizations (organization_key, display_name) "
        "VALUES (%s, %s) RETURNING id",
        (f"no-tz-{suffix}", "Sin zona"),
    )
    queue = _id(
        admin_conn,
        "INSERT INTO request_engine.service_queues (organization_id, queue_key, display_name) "
        "VALUES (%s, %s, 'Fila') RETURNING id",
        (org, f"queue-{suffix}"),
    )
    zone = admin_conn.execute(
        "SELECT request_engine.service_queue_timezone(%s, %s)", (org, queue)
    ).fetchone()
    assert zone == (PLATFORM_DEFAULT_TIMEZONE,)
    assert PLATFORM_DEFAULT_TIMEZONE == "America/Santo_Domingo"

    # The organization's own zone still wins.
    admin_conn.execute(
        "UPDATE request_engine.organizations SET default_timezone = 'America/New_York' "
        "WHERE id = %s",
        (org,),
    )
    assert admin_conn.execute(
        "SELECT request_engine.service_queue_timezone(%s, %s)", (org, queue)
    ).fetchone() == ("America/New_York",)
