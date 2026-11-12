"""World for staff acting through the business AGENT under their own delegation (E1).

A v17 clinic root (real owner grants and root Representations of the business Party),
two invited HUMAN staff with the app's recepción / profesional role presets (plus
``delegation.create`` / ``delegation.revoke`` so each person can connect their own
WhatsApp), and one active business AGENT with a deliberately different standing grant
and an owner-set tool/risk policy wide enough for staff work. Everything goes through
the real native HTTP stack on the restricted ``request_engine_app`` login; the admin
connection only bootstraps the platform provisioner and reads revisions/oracles.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString, cast
from uuid import UUID, uuid4

from httpx import AsyncClient
from psycopg import Connection

from request_engine.entrypoints.http.native_runtime import build_native_auth_runtime
from request_engine.platform.db.session import SessionFactory

from .agent_policy_support import provision_agent_policy
from .native_provisioning_support import workload_authority

PgConnection = Connection[Any]

DELEGATION_HEADER = "X-RE-Delegation-ID"

# The app's role presets (request-engine-app/packages/roles), restricted to what these
# journeys exercise, plus the two delegation capabilities the presets must gain.
RECEPCION = (
    "authority.read_self",
    "appointments.book",
    "appointments.cancel",
    "appointments.change_subject",
    "appointments.day_board",
    "appointments.find_slots",
    "appointments.read",
    "appointments.reschedule",
    "appointments.subject_override",
    "parties.lookup",
    "parties.register",
    "queue.list",
    "queue.staff_read",
    "queue.check_in",
    "queue.call_next",
    "queue.place",
    "queue.set_priority",
    "queue.return_to_waiting",
    "delegation.create",
    "delegation.revoke",
)
PROFESIONAL = (
    "authority.read_self",
    "appointments.day_board",
    "appointments.read",
    "parties.lookup",
    "queue.list",
    "queue.staff_read",
    "queue.call_next",
    "delegation.create",
    "delegation.revoke",
)
# What the owner delegates to configure a location from scratch and run the day.
OWNER_DELEGATED = (
    "authority.read_self",
    "business.get_info",
    "catalog.manage",
    "catalog.read_configuration",
    "booking.manage_supply",
    "booking.read_supply",
    "appointments.find_slots",
    "appointments.book",
    "appointments.read",
    "appointments.cancel",
    "appointments.reschedule",
    "appointments.subject_override",
    "appointments.change_subject",
    "appointments.day_board",
    "appointments.closure_offers_read",
    "parties.register",
    "parties.lookup",
    "queue.configure",
    "queue.configure_policy",
    "queue.read_configuration",
    "queue.list",
    "queue.staff_read",
    "queue.check_in",
    "queue.call_next",
    "queue.return_to_waiting",
    "communications.configure",
    "communications.read_configuration",
)
# The agent's own standing authority: one capability the profesional lacks, so a
# union of standing and delegated authority would be observable.
AGENT_STANDING = ("parties.register", "business.get_info")
AGENT_POLICY = tuple(
    sorted(set(OWNER_DELEGATED) | set(RECEPCION) - {"delegation.create", "delegation.revoke"})
)


@dataclass(frozen=True, slots=True)
class StaffDelegationWorld:
    organization_id: UUID
    business_party_id: UUID
    owner_id: UUID
    owner_token: str
    recepcion_id: UUID
    recepcion_membership_id: UUID
    recepcion_token: str
    profesional_id: UUID
    profesional_token: str
    agent_id: UUID
    agent_token: str


def _uuid_row(conn: PgConnection, query: LiteralString, params: tuple[object, ...]) -> UUID:
    row = conn.execute(query, params).fetchone()
    assert row is not None
    return cast(UUID, row[0])


def principal_revision(conn: PgConnection, principal_id: UUID) -> int:
    row = conn.execute(
        "SELECT authority_revision FROM request_engine.principals WHERE id = %s",
        (principal_id,),
    ).fetchone()
    assert row is not None
    return int(row[0])


def ikey(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


def headers(
    token: str,
    organization_id: UUID,
    key: str | None = None,
    *,
    delegation_id: UUID | None = None,
) -> dict[str, str]:
    result = {"Authorization": f"Bearer {token}", "X-RE-Organization-ID": str(organization_id)}
    if key is not None:
        result["Idempotency-Key"] = key
    if delegation_id is not None:
        result[DELEGATION_HEADER] = str(delegation_id)
    return result


def provision_v17_root(
    conn: PgConnection,
    *,
    identity_authority_id: UUID,
    native_identity_id: UUID,
    policy: str = "tenant-controller-v17",
) -> tuple[UUID, UUID, UUID]:
    provisioner_id = _uuid_row(
        conn,
        "INSERT INTO request_engine.principals (principal_plane, principal_kind, "
        "external_subject) VALUES ('platform', 'human', %s) RETURNING id",
        (f"staff-delegation-platform-{uuid4().hex}",),
    )
    conn.execute(
        """
        INSERT INTO request_engine.principal_authority_grants (
            principal_id, principal_plane, authority_plane, capability_key,
            delegable, provenance_kind, provenance_reference
        ) VALUES (%s, 'platform', 'platform', 'organization.provision', false,
                  'trust_bootstrap', %s)
        """,
        (provisioner_id, f"staff-delegation-root:{uuid4().hex}"),
    )
    organization_id, party_id, controller_id = uuid4(), uuid4(), uuid4()
    conn.execute(
        "SELECT set_config('request_engine.authenticated_principal_id', %s, false)",
        (str(provisioner_id),),
    )
    conn.execute(
        "SELECT set_config('request_engine.authority_revision', %s, false)",
        (str(principal_revision(conn, provisioner_id)),),
    )
    with conn.transaction():
        conn.execute("SET ROLE request_platform_control")
        try:
            conn.execute(
                "SELECT request_platform.select_initial_controller_policy(%s)",
                (policy,),
            )
            conn.execute(
                "SELECT * FROM request_platform.provision_native_organization_root("
                "%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    organization_id,
                    f"staff-delegation-{organization_id.hex}",
                    "Staff Delegation E2E",
                    party_id,
                    controller_id,
                    identity_authority_id,
                    native_identity_id,
                    f"staff-delegation-root:{uuid4().hex}",
                ),
            )
        finally:
            conn.execute("RESET ROLE")
    for setting in ("authenticated_principal_id", "authority_revision"):
        conn.execute("SELECT set_config(%s, '', false)", (f"request_engine.{setting}",))
    return organization_id, party_id, controller_id


async def login(client: AsyncClient, login_handle: str, password: str) -> str:
    response = await client.post(
        "/auth/native/sessions", json={"login_handle": login_handle, "password": password}
    )
    assert response.status_code == 201, response.text
    return cast(str, response.json()["access_token"])


async def replace_staff_authority(
    client: AsyncClient,
    conn: PgConnection,
    *,
    owner: str,
    organization_id: UUID,
    membership_id: UUID,
    principal_id: UUID,
    capabilities: tuple[str, ...],
) -> None:
    response = await client.put(
        f"/v1/staff/members/{membership_id}/authority",
        headers=headers(owner, organization_id, ikey("staff-authority")),
        json={
            "expected_authority_revision": principal_revision(conn, principal_id),
            "desired_capabilities": sorted(capabilities),
            "provenance_reference": "staff-delegation-e2e-role",
        },
    )
    assert response.status_code == 200, response.text


async def _invite_staff(
    client: AsyncClient,
    conn: PgConnection,
    *,
    owner: str,
    organization_id: UUID,
    identity_authority_id: UUID,
    native_identity_id: UUID,
    capabilities: tuple[str, ...],
) -> tuple[UUID, UUID]:
    invited = await client.post(
        "/v1/staff/members/native",
        headers=headers(owner, organization_id, ikey("staff-invite")),
        json={
            "identity_authority_id": str(identity_authority_id),
            "native_identity_id": str(native_identity_id),
            "provenance_reference": "staff-delegation-e2e-invite",
        },
    )
    assert invited.status_code == 201, invited.text
    membership_id = UUID(invited.json()["membership_id"])
    principal_id = UUID(invited.json()["principal_id"])
    activated = await client.put(
        f"/v1/staff/members/{membership_id}/status",
        headers=headers(owner, organization_id, ikey("staff-activate")),
        json={
            "expected_revision": 1,
            "target_status": "active",
            "provenance_reference": "staff-delegation-e2e-activate",
        },
    )
    assert activated.status_code == 200, activated.text
    await replace_staff_authority(
        client,
        conn,
        owner=owner,
        organization_id=organization_id,
        membership_id=membership_id,
        principal_id=principal_id,
        capabilities=capabilities,
    )
    return membership_id, principal_id


async def _provision_agent(
    client: AsyncClient, conn: PgConnection, *, owner: str, organization_id: UUID, owner_id: UUID
) -> tuple[UUID, str]:
    provisioned = await client.post(
        "/v1/agents",
        headers=headers(owner, organization_id, ikey("agent")),
        json={
            "identity_authority_id": str(workload_authority(conn)),
            "display_name": "Asistente del consultorio",
            "purpose": "patients and, under each person's delegation, the team",
            "sponsor_principal_id": str(owner_id),
            "operating_mode": "assisted",
            "credential_expires_at": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
            "provenance_reference": "staff-delegation-e2e-agent",
        },
    )
    assert provisioned.status_code == 201, provisioned.text
    agent_id = UUID(provisioned.json()["principal_id"])
    token = cast(str, provisioned.json()["workload_token"])
    activated = await client.put(
        f"/v1/agents/{agent_id}/status",
        headers=headers(owner, organization_id, ikey("agent-activate")),
        json={
            "expected_revision": 1,
            "target_status": "active",
            "provenance_reference": "staff-delegation-e2e-agent-activate",
        },
    )
    assert activated.status_code == 200, activated.text
    assigned = await client.put(
        f"/v1/agents/{agent_id}/authority",
        headers=headers(owner, organization_id, ikey("agent-authority")),
        json={
            "expected_authority_revision": principal_revision(conn, agent_id),
            "desired_capabilities": list(AGENT_STANDING),
            "provenance_reference": "staff-delegation-e2e-agent-authority",
        },
    )
    assert assigned.status_code == 200, assigned.text
    await provision_agent_policy(
        client,
        controller_headers=headers(owner, organization_id),
        agent_principal_id=agent_id,
        allowed_capabilities=list(AGENT_POLICY),
        risk_ceiling="external_commitment",
        max_mutations_per_minute=200,
    )
    return agent_id, token


def native_authority(conn: PgConnection) -> UUID:
    return _uuid_row(
        conn,
        "INSERT INTO request_engine.identity_authorities (kind, issuer_or_environment) "
        "VALUES ('native', %s) RETURNING id",
        (f"staff-delegation-e2e-{uuid4().hex}",),
    )


async def build_staff_delegation_world(
    client: AsyncClient,
    conn: PgConnection,
    session_factory: SessionFactory,
    *,
    authority_id: UUID,
    policy: str = "tenant-controller-v17",
) -> StaffDelegationWorld:
    runtime = build_native_auth_runtime(session_factory)
    passwords = {name: f"{name}-staff-delegation-pw-1" for name in ("owner", "rec", "pro")}
    identities = {
        name: await runtime.service.enroll_password_identity(
            identity_authority_id=authority_id,
            login_handle=f"{name}-{uuid4().hex}@example.test",
            password=password,
        )
        for name, password in passwords.items()
    }
    organization_id, party_id, owner_id = provision_v17_root(
        conn,
        identity_authority_id=authority_id,
        native_identity_id=identities["owner"].native_identity_id,
        policy=policy,
    )
    owner = await login(client, identities["owner"].login_handle, passwords["owner"])
    rec_membership, rec_id = await _invite_staff(
        client,
        conn,
        owner=owner,
        organization_id=organization_id,
        identity_authority_id=authority_id,
        native_identity_id=identities["rec"].native_identity_id,
        capabilities=RECEPCION,
    )
    _, pro_id = await _invite_staff(
        client,
        conn,
        owner=owner,
        organization_id=organization_id,
        identity_authority_id=authority_id,
        native_identity_id=identities["pro"].native_identity_id,
        capabilities=PROFESIONAL,
    )
    agent_id, agent_token = await _provision_agent(
        client, conn, owner=owner, organization_id=organization_id, owner_id=owner_id
    )
    return StaffDelegationWorld(
        organization_id=organization_id,
        business_party_id=party_id,
        owner_id=owner_id,
        owner_token=owner,
        recepcion_id=rec_id,
        recepcion_membership_id=rec_membership,
        recepcion_token=await login(client, identities["rec"].login_handle, passwords["rec"]),
        profesional_id=pro_id,
        profesional_token=await login(client, identities["pro"].login_handle, passwords["pro"]),
        agent_id=agent_id,
        agent_token=agent_token,
    )


async def delegate_to_agent(
    client: AsyncClient,
    world: StaffDelegationWorld,
    *,
    token: str,
    capabilities: tuple[str, ...],
    delegate_principal_id: UUID | None = None,
    expires_in: timedelta = timedelta(days=90),
    not_before_offset: timedelta = timedelta(minutes=1),
) -> Any:
    now = datetime.now(UTC)
    return await client.post(
        "/v1/delegations",
        headers=headers(token, world.organization_id, ikey("delegation")),
        json={
            "delegate_principal_id": str(delegate_principal_id or world.agent_id),
            "purpose": "staff_whatsapp",
            "allowed_capabilities": sorted(capabilities),
            "not_before": (now - not_before_offset).isoformat(),
            "expires_at": (now - not_before_offset + expires_in).isoformat(),
            "provenance_reference": "staff-delegation-e2e-connect-whatsapp",
        },
    )


async def delegation_id_for(
    client: AsyncClient, world: StaffDelegationWorld, *, token: str, capabilities: tuple[str, ...]
) -> UUID:
    created = await delegate_to_agent(client, world, token=token, capabilities=capabilities)
    assert created.status_code == 201, created.text
    return UUID(cast(str, created.json()["delegation_id"]))
