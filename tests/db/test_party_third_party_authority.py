"""PostgreSQL backstops for third-party authority (F1, migration 0009).

Protected guarantees: INV-CONTACT-POSSESSION-001, INV-PARTY-REPRESENTATION-001,
INV-PARTY-RELATIONSHIP-001 (and INV-AUTHORITY-001 / INV-TENANT-001).

Plausible defects that must turn this red:

* a number proven to be one person's own number also proven for another Party
  (S4 would then resolve an ambiguous holder);
* possession recorded on a number that belongs to somebody else, or surviving
  the contact point's deactivation;
* ``lock_inbound_contact_party_authority`` granting authority from a number that
  is merely registered (``verified``) but not possession-verified, from a shared
  family number, through a revoked/expired/foreign-scope Representation, through
  a relationship alone, for a non-appointment scope, or across tenants;
* a client-to-client Representation that never expires, can be re-pointed or
  deleted instead of revoked;
* a revocation not serializing with an in-flight admitted authority check (it
  must wait for it and deny the next one).

Execution boundary: real PostgreSQL 18; the authority function runs as a
least-privilege ``request_engine_app`` login with tenant context. Preconditions are
inserted with the admin connection; the outcomes under test are never seeded.
"""

from collections.abc import Callable
from typing import Any, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import Connection

PgConnection = Connection[Any]
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.invariant,
    pytest.mark.adversarial,
    pytest.mark.security,
]

_PHONE = "+18095550101"


def _id(conn: PgConnection, query: str, params: tuple[object, ...]) -> UUID:
    row = conn.execute(query, params).fetchone()  # type: ignore[arg-type]
    assert row is not None
    return cast(UUID, row[0])


def seed_organization(conn: PgConnection) -> tuple[UUID, UUID]:
    key = f"tp-{uuid4().hex}"
    organization_id = _id(
        conn,
        "INSERT INTO request_engine.organizations (organization_key, display_name) "
        "VALUES (%s, %s) RETURNING id",
        (key, key),
    )
    staff_id = _id(
        conn,
        "INSERT INTO request_engine.principals (organization_id, principal_kind, "
        "external_subject) VALUES (%s, 'human', %s) RETURNING id",
        (organization_id, f"staff-{uuid4().hex}"),
    )
    return organization_id, staff_id


def seed_party(conn: PgConnection, organization_id: UUID, name: str) -> UUID:
    return _id(
        conn,
        "INSERT INTO request_engine.parties (organization_id, party_kind, display_name) "
        "VALUES (%s, 'person', %s) RETURNING id",
        (organization_id, name),
    )


def seed_contact(
    conn: PgConnection,
    organization_id: UUID,
    party_id: UUID,
    value: str = _PHONE,
    *,
    belongs_to: UUID | None = None,
) -> UUID:
    return _id(
        conn,
        "INSERT INTO request_engine.party_contact_points (organization_id, party_id, channel, "
        "normalized_value, verified, source_kind, belongs_to_party_id) "
        "VALUES (%s, %s, 'whatsapp', %s, true, 'operator', %s) RETURNING id",
        (organization_id, party_id, value, belongs_to),
    )


def _prove_possession(conn: PgConnection, contact_point_id: UUID, staff_id: UUID) -> None:
    conn.execute(
        "UPDATE request_engine.party_contact_points SET possession_verified_at = "
        "clock_timestamp(), possession_method = 'staff_attested', "
        "possession_verified_by_principal_id = %s, possession_provenance = 'cédula vista' "
        "WHERE id = %s",
        (staff_id, contact_point_id),
    )


def _represent(
    conn: PgConnection,
    organization_id: UUID,
    staff_id: UUID,
    representative: UUID,
    represented: UUID,
    scope: str = "appointments.book",
    valid_until: str = "clock_timestamp() + interval '30 days'",
    valid_from: str = "clock_timestamp()",
) -> UUID:
    return _id(
        conn,
        "INSERT INTO request_engine.party_representations (organization_id, "
        "representative_party_id, represented_party_id, scope_key, authority_kind, "
        "grant_source, granted_by_principal_id, provenance_reference, valid_from, valid_until) "
        "VALUES (%s, %s, %s, %s, 'guardian', 'staff_verified_document', %s, "
        f"'acta de nacimiento', {valid_from}, {valid_until}) RETURNING id",
        (organization_id, representative, represented, scope, staff_id),
    )


def _authority(
    conn: PgConnection,
    organization_id: UUID,
    subject_party_id: UUID,
    scope: str = "appointments.book",
    value: str = _PHONE,
    *,
    hold: bool = False,
) -> list[tuple[Any, ...]]:
    """Run the authority check; ``hold`` keeps its transaction (and row locks) open."""

    conn.execute(
        "SELECT set_config('request_engine.organization_id', %s, false)", (str(organization_id),)
    )
    rows = conn.execute(
        "SELECT contact_point_id, acting_party_id, party_representation_id, authority_kind "
        "FROM request_engine.lock_inbound_contact_party_authority(%s, 'whatsapp', %s, %s, %s)",
        (organization_id, value, subject_party_id, scope),
    ).fetchall()
    if not hold:
        conn.rollback()
    return rows


def test_possession_is_unique_own_and_withdrawn_on_deactivation(admin_conn: PgConnection) -> None:
    organization_id, staff_id = seed_organization(admin_conn)
    mother, father, child = (
        seed_party(admin_conn, organization_id, n) for n in ("Ana", "Luis", "Mia")
    )
    mother_phone = seed_contact(admin_conn, organization_id, mother)
    father_phone = seed_contact(admin_conn, organization_id, father)
    child_phone = seed_contact(admin_conn, organization_id, child, belongs_to=mother)

    _prove_possession(admin_conn, mother_phone, staff_id)
    with pytest.raises(psycopg.errors.UniqueViolation):
        _prove_possession(admin_conn, father_phone, staff_id)
    with pytest.raises(psycopg.errors.CheckViolation):
        _prove_possession(admin_conn, child_phone, staff_id)
    with pytest.raises(psycopg.errors.CheckViolation):
        admin_conn.execute(
            "UPDATE request_engine.party_contact_points SET possession_verified_at = "
            "clock_timestamp() WHERE id = %s",
            (father_phone,),
        )
    with pytest.raises(psycopg.errors.CheckViolation):
        admin_conn.execute(
            "UPDATE request_engine.party_contact_points SET belongs_to_party_id = %s WHERE id = %s",
            (child, mother_phone),
        )

    admin_conn.execute(
        "UPDATE request_engine.party_contact_points SET active = false WHERE id = %s",
        (mother_phone,),
    )
    row = admin_conn.execute(
        "SELECT possession_verified_at, possession_method, possession_verified_by_principal_id, "
        "possession_provenance, verified FROM request_engine.party_contact_points WHERE id = %s",
        (mother_phone,),
    ).fetchone()
    assert row == (None, None, None, None, True)
    # Once withdrawn, the number may be proven for the person who really holds it.
    _prove_possession(admin_conn, father_phone, staff_id)


def test_inbound_contact_authority_holder_and_representative_paths(
    admin_conn: PgConnection, app_role_conn: PgConnection
) -> None:
    organization_id, staff_id = seed_organization(admin_conn)
    mother, child, stranger = (
        seed_party(admin_conn, organization_id, n) for n in ("Ana", "Mia", "Otro")
    )
    mother_phone = seed_contact(admin_conn, organization_id, mother)
    seed_contact(admin_conn, organization_id, child, belongs_to=mother)

    # Registered and operator-verified, but possession never proven: no authority.
    assert _authority(app_role_conn, organization_id, mother) == []

    _prove_possession(admin_conn, mother_phone, staff_id)
    assert _authority(app_role_conn, organization_id, mother) == [
        (mother_phone, mother, None, "self")
    ]
    assert _authority(app_role_conn, organization_id, mother, "appointments.manage") == [
        (mother_phone, mother, None, "self")
    ]
    # Holder authority covers the exact appointment, requests.submit (E8), waitlist
    # (E9) and the holder's own queue turn (0026: queue.join/queue.manage) scopes, and
    # nothing else.
    for scope in (
        "requests.submit",
        "waitlist.join",
        "waitlist.manage",
        "queue.join",
        "queue.manage",
    ):
        assert _authority(app_role_conn, organization_id, mother, scope) == [
            (mother_phone, mother, None, "self")
        ], scope
    for scope in ("requests.manage", "queue.status", "operations.manage_profile"):
        assert _authority(app_role_conn, organization_id, mother, scope) == [], scope
    # The shared family number on the child's record grants nothing on its own,
    # and neither does an informative relationship.
    admin_conn.execute(
        "INSERT INTO request_engine.party_relationships (organization_id, party_id, "
        "related_party_id, kind, source, provenance_reference, recorded_by_principal_id) "
        "VALUES (%s, %s, %s, 'guardian', 'staff_verified_document', 'acta', %s)",
        (organization_id, child, mother, staff_id),
    )
    assert _authority(app_role_conn, organization_id, child) == []

    grant = _represent(admin_conn, organization_id, staff_id, mother, child)
    assert _authority(app_role_conn, organization_id, child) == [
        (mother_phone, mother, grant, "guardian")
    ]
    # Exact scope: a book grant is not a manage grant.
    assert _authority(app_role_conn, organization_id, child, "appointments.manage") == []
    # A client-to-client Representation never reaches Requests, the waitlist or turns.
    for scope in ("requests.submit", "waitlist.join", "waitlist.manage", "queue.join"):
        assert _authority(app_role_conn, organization_id, child, scope) == [], scope
    # The grant names one represented Party only.
    assert _authority(app_role_conn, organization_id, stranger) == []

    admin_conn.execute(
        "UPDATE request_engine.party_representations SET status = 'revoked', "
        "revoked_at = clock_timestamp(), revoked_by_principal_id = %s WHERE id = %s",
        (staff_id, grant),
    )
    assert _authority(app_role_conn, organization_id, child) == []

    _represent(
        admin_conn,
        organization_id,
        staff_id,
        mother,
        child,
        valid_from="clock_timestamp() - interval '60 days'",
        valid_until="clock_timestamp() - interval '1 day'",
    )
    assert _authority(app_role_conn, organization_id, child) == []
    # Not yet valid either.
    admin_conn.execute(
        "UPDATE request_engine.party_representations SET status = 'revoked', "
        "revoked_at = clock_timestamp(), revoked_by_principal_id = %s "
        "WHERE represented_party_id = %s AND status = 'active'",
        (staff_id, child),
    )
    _represent(
        admin_conn,
        organization_id,
        staff_id,
        mother,
        child,
        valid_from="clock_timestamp() + interval '1 day'",
        valid_until="clock_timestamp() + interval '30 days'",
    )
    assert _authority(app_role_conn, organization_id, child) == []

    admin_conn.execute("UPDATE request_engine.parties SET active = false WHERE id = %s", (mother,))
    assert _authority(app_role_conn, organization_id, mother) == []


def test_inbound_contact_authority_is_tenant_opaque(
    admin_conn: PgConnection, app_role_conn: PgConnection
) -> None:
    first_org, first_staff = seed_organization(admin_conn)
    second_org, _ = seed_organization(admin_conn)
    holder = seed_party(admin_conn, first_org, "Ana")
    _prove_possession(admin_conn, seed_contact(admin_conn, first_org, holder), first_staff)

    app_role_conn.execute(
        "SELECT set_config('request_engine.organization_id', %s, false)", (str(second_org),)
    )
    # Asking with the foreign tenant's identifiers from another tenant context sees nothing.
    assert (
        app_role_conn.execute(
            "SELECT * FROM request_engine.lock_inbound_contact_party_authority("
            "%s, 'whatsapp', %s, %s, 'appointments.book')",
            (first_org, _PHONE, holder),
        ).fetchall()
        == []
    )
    for table in ("party_relationships", "party_representations", "third_party_consent_requests"):
        flags = admin_conn.execute(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class c JOIN pg_namespace n "
            "ON n.oid = c.relnamespace WHERE n.nspname = 'request_engine' AND relname = %s",
            (table,),
        ).fetchone()
        assert flags == (True, True), table
        privileges = admin_conn.execute(
            "SELECT has_table_privilege('request_engine_app', %s, 'DELETE'), "
            "has_table_privilege('request_engine_app', %s, 'TRUNCATE')",
            (f"request_engine.{table}", f"request_engine.{table}"),
        ).fetchone()
        assert privileges == (False, False), table


def test_representation_grants_expire_and_are_revoked_never_rewritten(
    admin_conn: PgConnection,
) -> None:
    organization_id, staff_id = seed_organization(admin_conn)
    mother, child, other = (
        seed_party(admin_conn, organization_id, n) for n in ("Ana", "Mia", "Leo")
    )

    with pytest.raises(psycopg.errors.CheckViolation):
        _represent(
            admin_conn,
            organization_id,
            staff_id,
            mother,
            child,
            valid_until="clock_timestamp() + interval '20 years'",
        )
    with pytest.raises(psycopg.errors.CheckViolation):
        _represent(admin_conn, organization_id, staff_id, mother, child, scope="requests.submit")
    with pytest.raises(psycopg.errors.CheckViolation):
        _represent(admin_conn, organization_id, staff_id, mother, mother)

    grant = _represent(admin_conn, organization_id, staff_id, mother, child)
    with pytest.raises(psycopg.errors.UniqueViolation):
        _represent(admin_conn, organization_id, staff_id, mother, child)
    with pytest.raises(psycopg.errors.CheckViolation):
        admin_conn.execute(
            "UPDATE request_engine.party_representations SET represented_party_id = %s "
            "WHERE id = %s",
            (other, grant),
        )
    with pytest.raises(psycopg.errors.CheckViolation):
        admin_conn.execute(
            "UPDATE request_engine.party_representations SET valid_until = valid_until + "
            "interval '1 day' WHERE id = %s",
            (grant,),
        )
    with pytest.raises(psycopg.errors.CheckViolation):
        admin_conn.execute(
            "DELETE FROM request_engine.party_representations WHERE id = %s", (grant,)
        )

    admin_conn.execute(
        "UPDATE request_engine.party_representations SET status = 'revoked', revoked_at = "
        "clock_timestamp(), revoked_by_principal_id = %s, revocation_reason = 'pidió quitarlo' "
        "WHERE id = %s",
        (staff_id, grant),
    )
    with pytest.raises(psycopg.errors.CheckViolation):
        admin_conn.execute(
            "UPDATE request_engine.party_representations SET status = 'active', "
            "revoked_at = NULL, revoked_by_principal_id = NULL WHERE id = %s",
            (grant,),
        )
    # A new grant after revocation is a new fact, not a resurrection.
    assert _represent(admin_conn, organization_id, staff_id, mother, child) != grant


def test_revocation_waits_for_admitted_authority_and_denies_the_next_check(
    admin_conn: PgConnection, app_role_conn_factory: Callable[[], PgConnection]
) -> None:
    organization_id, staff_id = seed_organization(admin_conn)
    mother, child = (seed_party(admin_conn, organization_id, n) for n in ("Ana", "Mia"))
    mother_phone = seed_contact(admin_conn, organization_id, mother)
    _prove_possession(admin_conn, mother_phone, staff_id)
    grant = _represent(admin_conn, organization_id, staff_id, mother, child)

    command = app_role_conn_factory()
    revoker = app_role_conn_factory()
    for conn in (command, revoker):
        conn.execute(
            "SELECT set_config('request_engine.organization_id', %s, false)",
            (str(organization_id),),
        )
    # Transaction 1: an appointment command admitted under the grant, not yet committed.
    assert _authority(command, organization_id, child, hold=True) == [
        (mother_phone, mother, grant, "guardian")
    ]

    # Transaction 2: revocation cannot slip under the admitted command.
    revoker.execute("SET lock_timeout = '300ms'")
    with pytest.raises(psycopg.errors.LockNotAvailable):
        revoker.execute(
            "UPDATE request_engine.party_representations SET status = 'revoked', "
            "revoked_at = clock_timestamp(), revoked_by_principal_id = %s WHERE id = %s",
            (staff_id, grant),
        )
    revoker.rollback()
    command.commit()

    revoker.execute(
        "SELECT set_config('request_engine.organization_id', %s, false)", (str(organization_id),)
    )
    revoker.execute(
        "UPDATE request_engine.party_representations SET status = 'revoked', "
        "revoked_at = clock_timestamp(), revoked_by_principal_id = %s WHERE id = %s",
        (staff_id, grant),
    )
    revoker.commit()
    assert _authority(command, organization_id, child) == []

    # Possession withdrawal serializes the same way on the contact point row.
    _represent(admin_conn, organization_id, staff_id, mother, child)
    assert _authority(command, organization_id, child, hold=True) != []
    revoker.execute(
        "SELECT set_config('request_engine.organization_id', %s, false)", (str(organization_id),)
    )
    revoker.execute("SET lock_timeout = '300ms'")
    with pytest.raises(psycopg.errors.LockNotAvailable):
        revoker.execute(
            "UPDATE request_engine.party_contact_points SET active = false WHERE id = %s",
            (mother_phone,),
        )
    revoker.rollback()
    command.rollback()
