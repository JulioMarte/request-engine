"""PostgreSQL backstops for channel-attested possession (E5, migration 0011).

Protected guarantee: INV-CHANNEL-POSSESSION-001.

Plausible defects that must turn this red: a shared family number attested to one of
its Parties; a non-WhatsApp channel attested; a staff possession downgraded or a lapsed
channel possession refreshed or moved; two concurrent first messages from one number
producing two possessions or a lost update; channel possession on a non-WhatsApp row.

Execution boundary: the attestation function runs as a least-privilege
``request_engine_app`` login with tenant context on PostgreSQL 18; preconditions use
the admin connection.
"""

from collections.abc import Callable
from typing import Any
from uuid import UUID

import psycopg
import pytest
from psycopg import Connection
from test_party_third_party_authority import seed_contact, seed_organization, seed_party

PgConnection = Connection[Any]
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.invariant,
    pytest.mark.adversarial,
    pytest.mark.security,
    pytest.mark.concurrency,
]
_NUMBER = "+18095550101"


def _attest(
    conn: PgConnection, organization_id: UUID, principal_id: UUID, channel: str = "whatsapp"
):
    conn.execute(
        "SELECT set_config('request_engine.organization_id', %s, false)", (str(organization_id),)
    )
    row = conn.execute(
        "SELECT request_engine.attest_inbound_contact_possession(%s, %s, %s, %s)",
        (organization_id, channel, _NUMBER, principal_id),
    ).fetchone()
    assert row is not None
    return row[0]


def _possession(conn: PgConnection, contact_point_id: UUID) -> tuple[Any, ...]:
    row = conn.execute(
        "SELECT possession_method, possession_last_attested_at FROM "
        "request_engine.party_contact_points WHERE id = %s",
        (contact_point_id,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def test_attestation_needs_one_own_whatsapp_holder_and_never_moves_possession(
    admin_conn: PgConnection, app_role_conn: PgConnection
) -> None:
    organization_id, staff_id = seed_organization(admin_conn)
    mother, child = (seed_party(admin_conn, organization_id, n) for n in ("Ana", "Mia"))
    mother_phone = seed_contact(admin_conn, organization_id, mother, _NUMBER)
    child_phone = seed_contact(admin_conn, organization_id, child, _NUMBER)

    # Two Parties list the number as their own: nobody is proven.
    assert _attest(app_role_conn, organization_id, staff_id) is None
    app_role_conn.commit()
    assert _possession(admin_conn, mother_phone) == (None, None)
    # Only WhatsApp proves control of a number.
    assert _attest(app_role_conn, organization_id, staff_id, channel="phone") is None
    app_role_conn.commit()

    admin_conn.execute(
        "UPDATE request_engine.party_contact_points SET belongs_to_party_id = %s WHERE id = %s",
        (mother, child_phone),
    )
    assert _attest(app_role_conn, organization_id, staff_id) == mother_phone
    app_role_conn.commit()
    method, first_seen = _possession(admin_conn, mother_phone)
    assert method == "channel_attested" and first_seen is not None
    # A later message refreshes a current channel possession.
    assert _attest(app_role_conn, organization_id, staff_id) == mother_phone
    app_role_conn.commit()
    assert _possession(admin_conn, mother_phone)[1] > first_seen

    # Lapsed (200 days of silence): never refreshed, never moved.
    admin_conn.execute(
        "UPDATE request_engine.party_contact_points SET possession_last_attested_at = "
        "clock_timestamp() - interval '200 days', possession_verified_at = "
        "clock_timestamp() - interval '300 days' WHERE id = %s",
        (mother_phone,),
    )
    lapsed = _possession(admin_conn, mother_phone)
    newcomer = seed_party(admin_conn, organization_id, "Nuevo")
    seed_contact(admin_conn, organization_id, newcomer, _NUMBER)
    assert _attest(app_role_conn, organization_id, staff_id) is None
    app_role_conn.commit()
    assert _possession(admin_conn, mother_phone) == lapsed
    possessed = admin_conn.execute(
        "SELECT count(*) FROM request_engine.party_contact_points "
        "WHERE normalized_value = %s AND possession_verified_at IS NOT NULL",
        (_NUMBER,),
    ).fetchone()
    assert possessed == (1,)

    # Staff possession is never downgraded by a channel attestation.
    admin_conn.execute(
        "UPDATE request_engine.party_contact_points SET possession_method = 'staff_attested', "
        "possession_last_attested_at = NULL WHERE id = %s",
        (mother_phone,),
    )
    assert _attest(app_role_conn, organization_id, staff_id) == mother_phone
    app_role_conn.commit()
    assert _possession(admin_conn, mother_phone) == ("staff_attested", None)

    with pytest.raises(psycopg.errors.CheckViolation):
        admin_conn.execute(
            "UPDATE request_engine.party_contact_points SET channel = 'phone', "
            "possession_method = 'channel_attested', possession_last_attested_at = "
            "clock_timestamp() WHERE id = %s",
            (mother_phone,),
        )


def test_concurrent_first_messages_record_one_channel_possession(
    admin_conn: PgConnection, app_role_conn_factory: Callable[[], PgConnection]
) -> None:
    organization_id, staff_id = seed_organization(admin_conn)
    holder = seed_party(admin_conn, organization_id, "Juan")
    phone = seed_contact(admin_conn, organization_id, holder, _NUMBER)
    first, second = app_role_conn_factory(), app_role_conn_factory()

    assert _attest(first, organization_id, staff_id) == phone  # holds the row lock
    second.execute("SET lock_timeout = '300ms'")
    with pytest.raises(psycopg.errors.LockNotAvailable):
        _attest(second, organization_id, staff_id)
    second.rollback()
    first.commit()
    # After the winner commits, the second message sees and refreshes the same row.
    second.execute("SET lock_timeout = '5s'")
    assert _attest(second, organization_id, staff_id) == phone
    second.commit()
    rows = admin_conn.execute(
        "SELECT id, possession_method FROM request_engine.party_contact_points "
        "WHERE possession_verified_at IS NOT NULL AND normalized_value = %s",
        (_NUMBER,),
    ).fetchall()
    assert rows == [(phone, "channel_attested")]
