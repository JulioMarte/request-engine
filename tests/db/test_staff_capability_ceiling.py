"""Staff roles of 135 capabilities travel end to end; PostgreSQL bounds the lists at 512.

Finding (2026-11-24): the app's «Administrador» role is 135 capabilities and every Staff list
was capped at 128, so nobody could be made administrator. Plausible defects caught: the
installed CHECKs on staff_invitations / staff_invitation_proposals still at 128 (or removed),
the HTTP body or the row guard refusing an administrator-sized role, or acceptance granting
only part of it. DB, idempotency, RLS, the row guards and native recipient auth are real.
"""

from typing import Any, LiteralString, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import Connection, sql
from test_staff_invitation_roles import (
    active_grants,
    invitation_client,
    recipient_bearer,
    role_world,
)

from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.capabilities import CAPABILITIES
from request_engine.platform.security.capability_types import AuthorityPlane

pytestmark = [pytest.mark.postgres, pytest.mark.security, pytest.mark.invariant]
PgConnection = Connection[Any]

_ADMINISTRATOR_SIZE = 135
_CEILING = 512
_CHECKS = (
    ("staff_invitations", "staff_invitations_intended_capabilities_check"),
    ("staff_invitation_proposals", "staff_invitation_proposals_intended_capabilities_check"),
)


def _installed_check(conn: PgConnection, table: str, constraint: str) -> str:
    row = conn.execute(
        "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c"
        " WHERE c.conrelid = %s::regclass AND c.conname = %s",
        (f"request_engine.{table}", constraint),
    ).fetchone()
    assert row is not None, f"{constraint} is missing"
    return str(row[0])


def test_installed_intended_capability_checks_accept_512_and_refuse_513(
    admin_conn: PgConnection,
) -> None:
    # Evaluate the INSTALLED expression itself (not a copy of the number) on a scratch table,
    # since the row guards would refuse made-up keys before the CHECK on the real tables.
    for table, constraint in _CHECKS:
        definition = _installed_check(admin_conn, table, constraint)
        scratch = f"cap_ceiling_{table}"
        admin_conn.execute(
            sql.SQL("CREATE TEMP TABLE {} (intended_capabilities text[] NOT NULL)").format(
                sql.Identifier(scratch)
            )
        )
        admin_conn.execute(
            # pg_get_constraintdef text comes from the catalog, not from any input.
            sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} {}").format(
                sql.Identifier(scratch),
                sql.Identifier(constraint),
                sql.SQL(cast(LiteralString, definition)),
            )
        )
        insert: LiteralString = "INSERT INTO {} VALUES (%s)"
        for size in (_ADMINISTRATOR_SIZE, _CEILING):
            admin_conn.execute(
                sql.SQL(insert).format(sql.Identifier(scratch)),
                ([f"x.c{i}" for i in range(size)],),
            )
        with pytest.raises(psycopg.errors.CheckViolation), admin_conn.transaction():
            admin_conn.execute(
                sql.SQL(insert).format(sql.Identifier(scratch)),
                ([f"x.c{i}" for i in range(_CEILING + 1)],),
            )


def _give_delegable(conn: PgConnection, org: UUID, principal: UUID, keys: list[str]) -> None:
    held = {
        row[0]
        for row in conn.execute(
            "SELECT capability_key FROM request_engine.principal_authority_grants"
            " WHERE principal_id=%s AND status='active'",
            (principal,),
        ).fetchall()
    }
    planes = {d.key: d.authority_plane.value for d in CAPABILITIES}
    for key in keys:
        if key in held:
            continue
        conn.execute(
            "INSERT INTO request_engine.principal_authority_grants ("
            " organization_id, principal_id, principal_plane, authority_plane, capability_key,"
            " delegable, granted_by_principal_id, provenance_kind, provenance_reference"
            ") VALUES (%s, %s, 'tenant', %s, %s, true, %s, 'authority_management', %s)",
            (org, principal, planes[key], key, principal, f"admin-role:{uuid4().hex}"),
        )


@pytest.mark.asyncio
async def test_an_administrator_sized_role_is_invited_and_applied_whole(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    actor, authority = role_world(admin_conn)
    role = sorted(
        d.key
        for d in CAPABILITIES
        if d.authority_plane in {AuthorityPlane.TENANT_CONTROL, AuthorityPlane.OPERATIONAL}
    )[:_ADMINISTRATOR_SIZE]
    assert len(role) == _ADMINISTRATOR_SIZE
    _give_delegable(admin_conn, actor.organization_id, actor.principal_id, role)

    async with invitation_client(command_session_factory, actor) as client:
        created = await client.post(
            "/v1/staff/invitations",
            headers={"Idempotency-Key": "administrator-role"},
            json={
                "delivery": "link",
                "recipient_phone_e164": "+1 809 555 0177",
                "intended_capabilities": list(reversed(role)),
                "provenance_reference": "panel: invitar administración",
            },
        )
        assert created.status_code == 201, created.text
        view = created.json()
        assert view["intended_capabilities"] == role
        oversized = await client.post(
            "/v1/staff/invitations",
            headers={"Idempotency-Key": "oversized-role"},
            json={
                "delivery": "link",
                "intended_capabilities": [f"x.c{i}" for i in range(_CEILING + 1)],
                "provenance_reference": "too many",
            },
        )
        assert oversized.status_code == 422, oversized.text

        bearer = await recipient_bearer(command_session_factory, authority)
        accepted = await client.post(
            f"/v1/staff/invitations/{view['invitation_id']}:accept",
            headers={"Authorization": f"Bearer {bearer}"},
            json={"token": view["acceptance_token"]},
        )

    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["capabilities_outcome"] == "applied"
    granted = active_grants(admin_conn, UUID(accepted.json()["principal_id"]))
    assert sorted(g[0] for g in granted) == role  # collation orders '_' and '.' differently
    assert all(g[1:] == (False, "staff_invitation", actor.principal_id) for g in granted)
    # Only the 135-key invitation exists: the oversized one left no row behind.
    assert admin_conn.execute(
        "SELECT count(*), max(cardinality(intended_capabilities))"
        " FROM request_engine.staff_invitations WHERE organization_id=%s",
        (actor.organization_id,),
    ).fetchone() == (1, _ADMINISTRATOR_SIZE)
