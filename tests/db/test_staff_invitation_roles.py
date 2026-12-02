"""Invitations by phone with a role on the real application role (INV-STAFF-INVITATION-ROLE-001).

Plausible defects caught: email still mandatory for a link invitation, an intended role
outside the inviter's delegable ceiling accepted at creation (Python or PostgreSQL), the
role not granted at acceptance or granted in a separate transaction, a role granted
after the inviter lost the authority to grant it, a partial role, the phone or role
mutable after creation, and the phone leaking into the audit trail. Only the email
secret backend is absent (link delivery needs none); DB, idempotency, RLS and native
recipient authentication are real.
"""

from datetime import UTC, datetime
from typing import Any, LiteralString
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from psycopg import Connection
from test_staff_membership_lifecycle import provision_staff_root

from request_engine.modules.tenancy.adapters.db.staff_invitation_commands import (
    PostgresStaffInvitationCommands,
)
from request_engine.modules.tenancy.api.staff_invitations import create_staff_invitation_router
from request_engine.modules.tenancy.api.staff_membership_errors import (
    add_staff_membership_error_handlers,
)
from request_engine.platform.db.native_human_auth_store import PostgresNativeHumanAuthStore
from request_engine.platform.db.native_session_reader import PostgresNativeSessionReader
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.native_http import NativeSessionHttpSubjectResolver
from request_engine.platform.security.native_human_auth import NativeHumanAuthService
from request_engine.platform.security.native_session import NativeSessionAuthenticator

pytestmark = [pytest.mark.postgres, pytest.mark.security, pytest.mark.invariant]
PgConnection = Connection[Any]
_ROLE = ["agent.provision", "staff.read"]


def role_world(conn: PgConnection, *, manage_authority: bool = True) -> tuple[ActorContext, UUID]:
    org, _party, principal, binding, _provisioner = provision_staff_root(conn)
    row = conn.execute(
        "SELECT identity_authority_id FROM request_engine.identity_bindings WHERE id=%s", (binding,)
    ).fetchone()
    assert row is not None
    capabilities: set[str] = {"staff.invite", "staff.read"}
    if manage_authority:
        capabilities.add("staff.manage_authority")
    actor = ActorContext(
        org, principal, frozenset(capabilities), authenticated_at=datetime.now(UTC)
    )
    return actor, row[0]


def invitation_client(sessions: SessionFactory, actor: ActorContext) -> AsyncClient:
    async def resolve_actor(_request: Request) -> ActorContext:
        return actor

    commands = PostgresStaffInvitationCommands(
        sessions, secret_delivery=None, delivery_recorder=None, acceptance_url=None
    )
    resolver = NativeSessionHttpSubjectResolver(
        NativeSessionAuthenticator(session_reader=PostgresNativeSessionReader(sessions))
    )
    app = FastAPI()
    add_staff_membership_error_handlers(app)
    app.include_router(
        create_staff_invitation_router(
            commands=commands, authenticated_actor=resolve_actor, subject_resolver=resolver
        )
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def recipient_bearer(sessions: SessionFactory, authority: UUID) -> str:
    service = NativeHumanAuthService(store=PostgresNativeHumanAuthStore(sessions))
    handle = f"recepcion-{uuid4().hex}@example.test"
    await service.enroll_password_identity(
        identity_authority_id=authority, login_handle=handle, password="role invitation pw 2026"
    )
    issued = await service.authenticate_password(
        identity_authority_id=authority, login_handle=handle, password="role invitation pw 2026"
    )
    return issued.raw_token


def active_grants(conn: PgConnection, principal: UUID) -> list[tuple[str, bool, str, UUID]]:
    return [
        (row[0], row[1], row[2], row[3])
        for row in conn.execute(
            "SELECT capability_key, delegable, provenance_kind, granted_by_principal_id"
            " FROM request_engine.principal_authority_grants"
            " WHERE principal_id=%s AND status='active' ORDER BY capability_key",
            (principal,),
        ).fetchall()
    ]


async def _phone_invitation(client: AsyncClient, key: str) -> dict[str, Any]:
    created = await client.post(
        "/v1/staff/invitations",
        headers={"Idempotency-Key": key},
        json={
            "delivery": "link",
            "recipient_phone_e164": "+1 (809) 555-0142",
            "intended_capabilities": list(reversed(_ROLE)),
            "provenance_reference": "whatsapp: invitar recepcionista",
        },
    )
    assert created.status_code == 201, created.text
    return dict(created.json())


@pytest.mark.asyncio
async def test_phone_invitation_without_email_applies_its_role_atomically_at_acceptance(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    actor, authority = role_world(admin_conn)
    async with invitation_client(command_session_factory, actor) as client:
        view = await _phone_invitation(client, "role-create")
        assert view["email"] is None
        assert view["recipient_phone_e164"] == "+18095550142"
        assert view["intended_capabilities"] == sorted(_ROLE)
        assert view["capabilities_outcome"] is None
        invitation_id = UUID(view["invitation_id"])
        # Nothing is granted before acceptance.
        assert admin_conn.execute(
            "SELECT count(*) FROM request_engine.staff_memberships WHERE organization_id=%s"
            " AND principal_id <> %s",
            (actor.organization_id, actor.principal_id),
        ).fetchone() == (0,)
        audit = admin_conn.execute(
            "SELECT details::text FROM request_engine.audit_records WHERE aggregate_id=%s",
            (invitation_id,),
        ).fetchone()
        assert audit is not None and "8095550142" not in audit[0]
        assert '"recipient_phone_recorded": true' in audit[0]

        bearer = await recipient_bearer(command_session_factory, authority)
        accepted = await client.post(
            f"/v1/staff/invitations/{invitation_id}:accept",
            headers={"Authorization": f"Bearer {bearer}"},
            json={"token": view["acceptance_token"]},
        )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["capabilities_outcome"] == "applied"
    member = UUID(accepted.json()["principal_id"])
    assert active_grants(admin_conn, member) == [
        (capability, False, "staff_invitation", actor.principal_id) for capability in sorted(_ROLE)
    ]
    accept_audit = admin_conn.execute(
        "SELECT details->>'intended_capabilities_outcome' FROM request_engine.audit_records"
        " WHERE aggregate_id=%s AND command_name='staff.invitation.accept'",
        (invitation_id,),
    ).fetchone()
    assert accept_audit == ("applied",)


@pytest.mark.asyncio
async def test_role_is_dropped_whole_when_the_inviter_lost_part_of_the_ceiling(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    actor, authority = role_world(admin_conn)
    async with invitation_client(command_session_factory, actor) as client:
        view = await _phone_invitation(client, "role-dropped")
        # The inviter loses ONE delegable capability of the role before acceptance.
        admin_conn.execute(
            "UPDATE request_engine.principal_authority_grants SET status='revoked',"
            " revision=revision+1, revoked_at=clock_timestamp(), revoked_by_principal_id=%s"
            " WHERE principal_id=%s AND capability_key='agent.provision' AND status='active'",
            (actor.principal_id, actor.principal_id),
        )
        bearer = await recipient_bearer(command_session_factory, authority)
        accepted = await client.post(
            f"/v1/staff/invitations/{view['invitation_id']}:accept",
            headers={"Authorization": f"Bearer {bearer}"},
            json={"token": view["acceptance_token"]},
        )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "accepted"
    assert accepted.json()["capabilities_outcome"] == "dropped"
    # Never a partial role: staff.read was still within the ceiling but is not granted.
    assert active_grants(admin_conn, UUID(accepted.json()["principal_id"])) == []


@pytest.mark.asyncio
async def test_role_outside_the_ceiling_or_without_authority_management_is_refused(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    actor, _authority = role_world(admin_conn)
    held = {
        row[0]
        for row in admin_conn.execute(
            "SELECT capability_key FROM request_engine.principal_authority_grants"
            " WHERE principal_id=%s AND status='active' AND delegable",
            (actor.principal_id,),
        ).fetchall()
    }
    outside = "staff.propose_invitation"
    assert outside not in held
    body = {
        "delivery": "link",
        "intended_capabilities": [outside],
        "provenance_reference": "above my ceiling",
    }
    async with invitation_client(command_session_factory, actor) as client:
        refused = await client.post(
            "/v1/staff/invitations", headers={"Idempotency-Key": "outside"}, json=body
        )
        assert refused.status_code == 403, refused.text
        bad_phone = await client.post(
            "/v1/staff/invitations",
            headers={"Idempotency-Key": "bad-phone"},
            json={
                "delivery": "link",
                "recipient_phone_e164": "809-555",
                "provenance_reference": "x",
            },
        )
        assert bad_phone.status_code in {400, 422}, bad_phone.text
        no_email = await client.post(
            "/v1/staff/invitations",
            headers={"Idempotency-Key": "no-email"},
            json={"provenance_reference": "email delivery without email"},
        )
        assert no_email.status_code == 422, no_email.text
    narrow, _ = role_world(admin_conn, manage_authority=False)
    async with invitation_client(command_session_factory, narrow) as client:
        no_manage = await client.post(
            "/v1/staff/invitations",
            headers={"Idempotency-Key": "no-manage"},
            json={**body, "intended_capabilities": ["staff.read"]},
        )
        assert no_manage.status_code == 403, no_manage.text
    for organization in (actor.organization_id, narrow.organization_id):
        assert admin_conn.execute(
            "SELECT count(*) FROM request_engine.staff_invitations WHERE organization_id=%s",
            (organization,),
        ).fetchone() == (0,)


@pytest.mark.asyncio
async def test_database_guard_rejects_ceiling_bypass_and_role_or_phone_rewrites(
    admin_conn: PgConnection, command_session_factory: SessionFactory, app_role_conn: PgConnection
) -> None:
    actor, _authority = role_world(admin_conn)
    async with invitation_client(command_session_factory, actor) as client:
        view = await _phone_invitation(client, "role-guard")

    def as_actor(statement: LiteralString, params: tuple[object, ...]) -> str | None:
        try:
            with app_role_conn.transaction():
                app_role_conn.execute(
                    "SELECT set_config('request_engine.organization_id', %s, true),"
                    " set_config('request_engine.authenticated_principal_id', %s, true)",
                    (str(actor.organization_id), str(actor.principal_id)),
                )
                app_role_conn.execute(statement, params)
        except psycopg.Error as exc:
            return exc.sqlstate
        return None

    # Direct insert bypassing Python: the row guard still enforces the ceiling.
    assert (
        as_actor(
            "INSERT INTO request_engine.staff_invitations (id, organization_id,"
            " invited_by_principal_id, provenance_reference, token_digest, expires_at,"
            " delivery_channel, intended_capabilities) VALUES (%s,%s,%s,'bypass',%s,"
            " clock_timestamp() + interval '1 day','link',%s)",
            (
                uuid4(),
                actor.organization_id,
                actor.principal_id,
                "a" * 64,
                ["staff.propose_invitation"],
            ),
        )
        == "42501"
    )
    rewrites: tuple[tuple[LiteralString, object], ...] = (
        (
            "UPDATE request_engine.staff_invitations SET intended_capabilities=%s,"
            " revision=revision+1 WHERE id=%s",
            ["staff.read"],
        ),
        (
            "UPDATE request_engine.staff_invitations SET recipient_phone_e164=%s,"
            " revision=revision+1 WHERE id=%s",
            "+18095550199",
        ),
    )
    for statement, value in rewrites:
        assert as_actor(statement, (value, UUID(view["invitation_id"]))) == "23514"
