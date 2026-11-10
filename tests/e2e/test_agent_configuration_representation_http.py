"""A business AGENT configures the business only through a HUMAN-granted Representation.

Protected guarantees: INV-AGENT-REPRESENTATION-001, INV-AGENT-RISK-001,
INV-AUTHORITY-001 and INV-STAFF-REPRESENTATION-001 (unchanged for humans).
Plausible defects this proof catches: configuration capabilities left unclassified
(agent always denied) or the grant operation left agent-executable; an agent
configuring with capabilities but no Representation; a grantor delegating more than
its own delegable Representations; a foreign-tenant or HUMAN target accepted through
the agent path; the agent vocabulary admitting discovery scopes; replace/revoke not
reaching the very next request; terminal agent revocation leaving Representations
active; receipt replay re-executing. The app runs through the real native HTTP stack
on the restricted ``request_engine_app`` login; the admin connection is used only for
fixture setup that has no HTTP path (a second plausible manager) and as an oracle.
"""

from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString, cast
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response
from psycopg import Connection

from request_engine.entrypoints.http.app import create_native_app
from request_engine.entrypoints.http.native_runtime import build_native_auth_runtime
from request_engine.platform.db.session import SessionFactory

from .agent_policy_support import provision_agent_policy
from .booking_world_support import TIMEZONE
from .native_provisioning_support import workload_authority

PgConnection = Connection[Any]
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.postgres,
    pytest.mark.security,
    pytest.mark.invariant,
]
_SIGNING_KEY = b"agent-representation-e2e-signing-key-v1"
_PROFILE = "operations.manage_profile"
_SUPPLY = "operations.manage_supply"
_TERMS = "operations.manage_terms"
_AGENT_CAPABILITIES = ["catalog.manage", "catalog.read_configuration"]


def _uuid_row(conn: PgConnection, query: LiteralString, params: tuple[object, ...]) -> UUID:
    row = conn.execute(query, params).fetchone()
    assert row is not None
    return cast(UUID, row[0])


def _provision_tenant_root(
    conn: PgConnection, *, identity_authority_id: UUID, native_identity_id: UUID
) -> tuple[UUID, UUID, UUID]:
    provisioner_id = _uuid_row(
        conn,
        """
        INSERT INTO request_engine.principals (principal_plane, principal_kind, external_subject)
        VALUES ('platform', 'human', %s) RETURNING id
        """,
        (f"agent-rep-platform-{uuid4().hex}",),
    )
    conn.execute(
        """
        INSERT INTO request_engine.principal_authority_grants (
            principal_id, principal_plane, authority_plane, capability_key,
            delegable, provenance_kind, provenance_reference
        ) VALUES (%s, 'platform', 'platform', 'organization.provision', false,
                  'trust_bootstrap', %s)
        """,
        (provisioner_id, f"agent-rep-root:{uuid4().hex}"),
    )
    revision = conn.execute(
        "SELECT authority_revision FROM request_engine.principals WHERE id = %s",
        (provisioner_id,),
    ).fetchone()
    assert revision is not None
    organization_id, party_id, controller_id = uuid4(), uuid4(), uuid4()
    conn.execute(
        "SELECT set_config('request_engine.authenticated_principal_id', %s, false)",
        (str(provisioner_id),),
    )
    conn.execute(
        "SELECT set_config('request_engine.authority_revision', %s, false)",
        (str(int(revision[0])),),
    )
    with conn.transaction():
        conn.execute("SET ROLE request_platform_control")
        try:
            # The current fresh-organization policy: a real clinic owner's grants and
            # root (delegable) Representations of the business Party.
            conn.execute(
                "SELECT request_platform.select_initial_controller_policy(%s)",
                ("tenant-controller-v11",),
            )
            conn.execute(
                "SELECT * FROM request_platform.provision_native_organization_root("
                "%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    organization_id,
                    f"agent-rep-{organization_id.hex}",
                    "Agent Representation E2E",
                    party_id,
                    controller_id,
                    identity_authority_id,
                    native_identity_id,
                    f"agent-rep-root:{uuid4().hex}",
                ),
            )
        finally:
            conn.execute("RESET ROLE")
    for setting in ("authenticated_principal_id", "authority_revision"):
        conn.execute("SELECT set_config(%s, '', false)", (f"request_engine.{setting}",))
    return organization_id, party_id, controller_id


def _headers(token: str, organization_id: UUID, key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}", "X-RE-Organization-ID": str(organization_id)}
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def _ikey(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


async def _login(client: AsyncClient, login_handle: str, password: str) -> str:
    response = await client.post(
        "/auth/native/sessions", json={"login_handle": login_handle, "password": password}
    )
    assert response.status_code == 201, response.text
    return cast(str, response.json()["access_token"])


async def _agent_revision(
    client: AsyncClient, token: str, organization_id: UUID, agent_id: UUID
) -> int:
    detail = await client.get(f"/v1/agents/{agent_id}", headers=_headers(token, organization_id))
    assert detail.status_code == 200, detail.text
    return int(detail.json()["authority_revision"])


async def _provision_agent(
    client: AsyncClient,
    conn: PgConnection,
    *,
    owner: str,
    organization_id: UUID,
    sponsor_id: UUID,
) -> tuple[UUID, str]:
    provisioned = await client.post(
        "/v1/agents",
        headers=_headers(owner, organization_id, _ikey("agent-provision")),
        json={
            "identity_authority_id": str(workload_authority(conn)),
            "display_name": "Business configuration assistant",
            "purpose": "configure the business after the owner confirms each change",
            "sponsor_principal_id": str(sponsor_id),
            "operating_mode": "assisted",
            "credential_expires_at": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
            "provenance_reference": "agent-rep-e2e-provision",
        },
    )
    assert provisioned.status_code == 201, provisioned.text
    agent_id = UUID(provisioned.json()["principal_id"])
    token = cast(str, provisioned.json()["workload_token"])
    activated = await client.put(
        f"/v1/agents/{agent_id}/status",
        headers=_headers(owner, organization_id, _ikey("agent-activate")),
        json={
            "expected_revision": 1,
            "target_status": "active",
            "provenance_reference": "agent-rep-e2e-activate",
        },
    )
    assert activated.status_code == 200, activated.text
    assigned = await client.put(
        f"/v1/agents/{agent_id}/authority",
        headers=_headers(owner, organization_id, _ikey("agent-authority")),
        json={
            "expected_authority_revision": await _agent_revision(
                client, owner, organization_id, agent_id
            ),
            "desired_capabilities": _AGENT_CAPABILITIES,
            "provenance_reference": "agent-rep-e2e-authority",
        },
    )
    assert assigned.status_code == 200, assigned.text
    await provision_agent_policy(
        client,
        controller_headers=_headers(owner, organization_id),
        agent_principal_id=agent_id,
        allowed_capabilities=_AGENT_CAPABILITIES,
        risk_ceiling="external_commitment",
    )
    return agent_id, token


async def _grant(
    client: AsyncClient,
    token: str,
    organization_id: UUID,
    agent_id: UUID,
    party_id: UUID,
    *,
    expected_revision: int,
    scopes: list[str],
    key: str | None = None,
) -> Response:
    return await client.put(
        f"/v1/agents/{agent_id}/representations/{party_id}",
        headers=_headers(token, organization_id, key or _ikey("agent-rep")),
        json={
            "expected_authority_revision": expected_revision,
            "desired_scopes": scopes,
            "provenance_reference": "agent-rep-e2e-owner-confirmed-at-activation",
        },
    )


async def _location_revision(
    client: AsyncClient, token: str, organization_id: UUID, location_id: UUID, party_id: UUID
) -> Response:
    return await client.get(
        f"/v1/catalog/locations/{location_id}/configuration",
        headers=_headers(token, organization_id),
        params={"authority_party_id": str(party_id)},
    )


async def _replace_hours(
    client: AsyncClient,
    token: str,
    organization_id: UUID,
    location_id: UUID,
    party_id: UUID,
    revision: int,
) -> Response:
    return await client.put(
        f"/v1/operations/locations/{location_id}/hours",
        headers=_headers(token, organization_id, _ikey("hours")),
        json={
            "authority_party_id": str(party_id),
            "expected_operational_revision": revision,
            "windows": [
                {"weekday": weekday, "local_start": "09:00:00", "local_end": "13:00:00"}
                for weekday in range(6)
            ],
        },
    )


def _active_rows(conn: PgConnection, principal_id: UUID) -> list[tuple[Any, ...]]:
    return conn.execute(
        """
        SELECT scope_key, delegable, granted_by_principal_id
          FROM request_engine.representations
         WHERE principal_id = %s AND status = 'active'
         ORDER BY scope_key
        """,
        (principal_id,),
    ).fetchall()


@pytest.mark.asyncio
async def test_agent_configures_with_granted_representation_and_loses_it_on_revoke(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    authority_id = _uuid_row(
        conn,
        "INSERT INTO request_engine.identity_authorities (kind, issuer_or_environment) "
        "VALUES ('native', %s) RETURNING id",
        (f"agent-rep-e2e-{uuid4().hex}",),
    )
    runtime = build_native_auth_runtime(e2e_session_factory)
    passwords = {name: f"{name}-agent-rep-password-1" for name in ("owner", "admin", "foreign")}
    identities = {
        name: await runtime.service.enroll_password_identity(
            identity_authority_id=authority_id,
            login_handle=f"{name}-{uuid4().hex}@example.test",
            password=password,
        )
        for name, password in passwords.items()
    }
    organization_id, party_id, owner_id = _provision_tenant_root(
        conn,
        identity_authority_id=authority_id,
        native_identity_id=identities["owner"].native_identity_id,
    )
    foreign_org, foreign_party, foreign_owner_id = _provision_tenant_root(
        conn,
        identity_authority_id=authority_id,
        native_identity_id=identities["foreign"].native_identity_id,
    )
    app = create_native_app(
        session_factory=e2e_session_factory,
        native_identity_authority_id=authority_id,
        appointment_option_signing_key=_SIGNING_KEY,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        owner = await _login(client, identities["owner"].login_handle, passwords["owner"])
        location = await client.post(
            "/v1/operations/locations",
            headers=_headers(owner, organization_id, _ikey("location")),
            json={
                "authority_party_id": str(party_id),
                "location_key": f"main-{uuid4().hex[:12]}",
                "display_name": "Main clinic",
                "timezone": TIMEZONE,
            },
        )
        assert location.status_code in {200, 201}, location.text
        location_id = UUID(location.json()["location_id"])
        agent_id, agent = await _provision_agent(
            client, conn, owner=owner, organization_id=organization_id, sponsor_id=owner_id
        )

        # Capabilities + policy alone are not enough: no Representation yet.
        unauthorized = await _replace_hours(
            client, agent, organization_id, location_id, party_id, 1
        )
        assert unauthorized.status_code == 403, unauthorized.text
        assert unauthorized.json()["error"]["code"] == "operational_authority_required"
        assert _active_rows(conn, agent_id) == []

        revision = await _agent_revision(client, owner, organization_id, agent_id)
        # The agent can never invoke the grant itself (AUTHORITY_CHANGE is banned).
        self_grant = await _grant(
            client,
            agent,
            organization_id,
            agent_id,
            party_id,
            expected_revision=revision,
            scopes=[_PROFILE],
        )
        assert self_grant.status_code == 403, self_grant.text
        assert self_grant.json()["error"]["code"] == "agent_risk_denied"
        # Discovery is outside the agent vocabulary; a stale revision changes nothing;
        # a HUMAN principal is not an agent target.
        discovery = await _grant(
            client,
            owner,
            organization_id,
            agent_id,
            party_id,
            expected_revision=revision,
            scopes=["operations.manage_discovery"],
        )
        assert discovery.status_code == 422, discovery.text
        stale = await _grant(
            client,
            owner,
            organization_id,
            agent_id,
            party_id,
            expected_revision=revision - 1,
            scopes=[_PROFILE],
        )
        assert stale.status_code == 409, stale.text
        human_target = await _grant(
            client,
            owner,
            organization_id,
            owner_id,
            party_id,
            expected_revision=revision,
            scopes=[_PROFILE],
        )
        assert human_target.status_code == 404, human_target.text
        foreign_party_grant = await _grant(
            client,
            owner,
            organization_id,
            agent_id,
            foreign_party,
            expected_revision=revision,
            scopes=[_PROFILE],
        )
        assert foreign_party_grant.status_code == 404, foreign_party_grant.text
        assert _active_rows(conn, agent_id) == []

        key = _ikey("agent-rep-grant")
        granted = await _grant(
            client,
            owner,
            organization_id,
            agent_id,
            party_id,
            expected_revision=revision,
            scopes=[_TERMS, _PROFILE, _SUPPLY],
            key=key,
        )
        assert granted.status_code == 200, granted.text
        body = granted.json()
        assert body["scopes"] == body["added"] == [_PROFILE, _SUPPLY, _TERMS]
        assert body["removed"] == []
        assert body["authority_revision"] > revision
        replay = await _grant(
            client,
            owner,
            organization_id,
            agent_id,
            party_id,
            expected_revision=revision,
            scopes=[_TERMS, _PROFILE, _SUPPLY],
            key=key,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json() == body
        assert _active_rows(conn, agent_id) == [
            (_PROFILE, False, owner_id),
            (_SUPPLY, False, owner_id),
            (_TERMS, False, owner_id),
        ]
        listed = await client.get(
            f"/v1/agents/{agent_id}/representations", headers=_headers(owner, organization_id)
        )
        assert listed.status_code == 200, listed.text
        assert listed.json()["authority_revision"] == body["authority_revision"]
        assert {
            (item["scope_key"], item["delegable"]) for item in listed.json()["representations"]
        } == {(_PROFILE, False), (_SUPPLY, False), (_TERMS, False)}

        # The agent now configures: read the revision, hours, exception, holiday,
        # offering and price, as the AGENT principal.
        config = await _location_revision(client, agent, organization_id, location_id, party_id)
        assert config.status_code == 200, config.text
        hours = await _replace_hours(
            client,
            agent,
            organization_id,
            location_id,
            party_id,
            int(config.json()["operational_revision"]),
        )
        assert hours.status_code == 200, hours.text
        assert len(hours.json()["windows"]) == 6
        closed_day = datetime(2031, 3, 4, tzinfo=UTC)
        exception = await client.put(
            f"/v1/operations/locations/{location_id}/hours-exceptions",
            headers=_headers(agent, organization_id, _ikey("hours-exception")),
            json={
                "authority_party_id": str(party_id),
                "expected_operational_revision": hours.json()["operational_revision"],
                "start_at": closed_day.isoformat(),
                "end_at": (closed_day + timedelta(days=1)).isoformat(),
                "exception_kind": "unavailable",
                "reason": "owner closes this day",
            },
        )
        assert exception.status_code == 200, exception.text
        holidays = await client.put(
            "/v1/operations/organization/holidays",
            headers=_headers(agent, organization_id, _ikey("holidays")),
            json={
                "authority_party_id": str(party_id),
                "holidays": [{"date": "2031-12-25", "reason": "Navidad"}],
            },
        )
        assert holidays.status_code == 200, holidays.text
        offering = await client.post(
            "/v1/catalog/offerings",
            headers=_headers(agent, organization_id, _ikey("offering")),
            json={
                "authority_party_id": str(party_id),
                "offering_key": f"consulta-{uuid4().hex[:12]}",
                "display_name": "Consulta general",
                "duration_minutes": 30,
                "bookable": True,
            },
        )
        assert offering.status_code == 201, offering.text
        version_id = offering.json()["offering_version_id"]
        price = await client.put(
            f"/v1/operations/offering-versions/{version_id}/booking-terms",
            headers=_headers(agent, organization_id, _ikey("terms")),
            json={"authority_party_id": str(party_id), "amount": "1500.00", "currency": "DOP"},
        )
        assert price.status_code == 200, price.text
        stored = conn.execute(
            """
            SELECT t.amount, t.currency FROM request_engine.offering_version_booking_terms t
             WHERE t.offering_version_id = %s
            """,
            (UUID(version_id),),
        ).fetchone()
        assert stored is not None and str(stored[0]).startswith("1500") and stored[1] == "DOP"
        audit_actor = conn.execute(
            """
            SELECT count(*) FROM request_engine.audit_records
             WHERE organization_id = %s AND actor_principal_id = %s
            """,
            (organization_id, agent_id),
        ).fetchone()
        assert audit_actor is not None and audit_actor[0] >= 5

        # A second human manager holding agent.manage_authority but only a
        # staff-delegated (non-delegable) Representation cannot exceed its ceiling.
        invited = await client.post(
            "/v1/staff/members/native",
            headers=_headers(owner, organization_id, _ikey("invite")),
            json={
                "identity_authority_id": str(authority_id),
                "native_identity_id": str(identities["admin"].native_identity_id),
                "provenance_reference": "agent-rep-e2e-invite",
            },
        )
        assert invited.status_code == 201, invited.text
        membership_id = UUID(invited.json()["membership_id"])
        activated = await client.put(
            f"/v1/staff/members/{membership_id}/status",
            headers=_headers(owner, organization_id, _ikey("activate")),
            json={
                "expected_revision": 1,
                "target_status": "active",
                "provenance_reference": "agent-rep-e2e-activate-member",
            },
        )
        assert activated.status_code == 200, activated.text
        admin_id = _uuid_row(
            conn,
            "SELECT principal_id FROM request_engine.staff_memberships WHERE id = %s",
            (membership_id,),
        )
        member = await client.get(
            f"/v1/staff/members/{membership_id}", headers=_headers(owner, organization_id)
        )
        delegated = await client.put(
            f"/v1/staff/members/{membership_id}/representations/{party_id}",
            headers=_headers(owner, organization_id, _ikey("staff-rep")),
            json={
                "expected_authority_revision": member.json()["authority_revision"],
                "desired_scopes": [_PROFILE],
                "provenance_reference": "agent-rep-e2e-staff-delegation",
            },
        )
        assert delegated.status_code == 200, delegated.text
        conn.execute(
            """
            INSERT INTO request_engine.principal_authority_grants (
                organization_id, principal_id, principal_plane, authority_plane,
                capability_key, delegable, granted_by_principal_id,
                provenance_kind, provenance_reference
            )
            SELECT %s, %s, 'tenant', 'tenant_control', capability_key, false, %s,
                   'authority_management', 'agent-rep-e2e-fixture-manager'
              FROM (VALUES ('agent.manage_authority'), ('agent.read')) AS caps(capability_key)
            """,
            (organization_id, admin_id, owner_id),
        )
        admin = await _login(client, identities["admin"].login_handle, passwords["admin"])
        current = await _agent_revision(client, admin, organization_id, agent_id)
        exceeds = await _grant(
            client,
            admin,
            organization_id,
            agent_id,
            party_id,
            expected_revision=current,
            scopes=[_PROFILE, _SUPPLY, _TERMS],
        )
        assert exceeds.status_code == 403, exceeds.text
        assert len(_active_rows(conn, agent_id)) == 3

        # Cross-tenant: a foreign agent is invisible to this tenant's manager.
        foreign_owner = await _login(
            client, identities["foreign"].login_handle, passwords["foreign"]
        )
        foreign_agent_id, _ = await _provision_agent(
            client,
            conn,
            owner=foreign_owner,
            organization_id=foreign_org,
            sponsor_id=foreign_owner_id,
        )
        cross = await _grant(
            client,
            owner,
            organization_id,
            foreign_agent_id,
            party_id,
            expected_revision=1,
            scopes=[_PROFILE],
        )
        assert cross.status_code == 404, cross.text
        assert _active_rows(conn, foreign_agent_id) == []

        # Revocation reaches the agent's very next request.
        revoked = await _grant(
            client,
            owner,
            organization_id,
            agent_id,
            party_id,
            expected_revision=await _agent_revision(client, owner, organization_id, agent_id),
            scopes=[],
        )
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["removed"] == [_PROFILE, _SUPPLY, _TERMS]
        assert revoked.json()["scopes"] == []
        after = await _location_revision(client, agent, organization_id, location_id, party_id)
        assert after.status_code == 403, after.text
        assert after.json()["error"]["code"] == "operational_authority_required"
        assert _active_rows(conn, agent_id) == []

        # Terminal agent revocation also ends any Representation it holds.
        regranted = await _grant(
            client,
            owner,
            organization_id,
            agent_id,
            party_id,
            expected_revision=await _agent_revision(client, owner, organization_id, agent_id),
            scopes=[_PROFILE],
        )
        assert regranted.status_code == 200, regranted.text
        profile_revision = (
            await client.get(f"/v1/agents/{agent_id}", headers=_headers(owner, organization_id))
        ).json()["profile_revision"]
        terminated = await client.put(
            f"/v1/agents/{agent_id}/status",
            headers=_headers(owner, organization_id, _ikey("agent-revoke")),
            json={
                "expected_revision": profile_revision,
                "target_status": "revoked",
                "provenance_reference": "agent-rep-e2e-revoke-agent",
            },
        )
        assert terminated.status_code == 200, terminated.text
        assert _active_rows(conn, agent_id) == []
        revoked_rows = conn.execute(
            """
            SELECT count(*), bool_and(revoked_by_principal_id = %s AND revoked_at IS NOT NULL)
              FROM request_engine.representations
             WHERE principal_id = %s AND status = 'revoked'
            """,
            (owner_id, agent_id),
        ).fetchone()
        assert revoked_rows == (4, True)
        audit = conn.execute(
            """
            SELECT count(*) FROM request_engine.audit_records
             WHERE organization_id = %s AND command_name = 'agent.manage_authority'
               AND details->>'action' = 'representation_replace'
            """,
            (organization_id,),
        ).fetchone()
        # grant, revoke, re-grant; replay and refusals add nothing.
        assert audit == (3,)
