"""Frozen initial authority is private configuration, never a runtime wildcard."""

import asyncio
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from owner_authority_oracle import (
    V10_GRANTS,
    V11_ADDED,
    V12_ADDED,
    V13_ADDED,
    V14_ADDED,
    V15_ADDED,
    V16_ADDED,
    V17_ADDED,
    V18_ADDED,
    V19_ADDED,
    V20_ADDED,
    V21_ADDED,
)
from platform_provisioning_support import platform_grant, platform_principal, principal_revision
from psycopg import Connection, Error

from request_engine.entrypoints.http.native_runtime import build_native_auth_runtime
from request_engine.modules.tenancy.adapters.db.native_platform_provisioning_commands import (
    PostgresNativePlatformProvisioningCommands,
)
from request_engine.modules.tenancy.api.native_platform_provisioning import (
    install_native_platform_provisioning_http,
)
from request_engine.modules.tenancy.application.commands.native_platform_provisioning import (
    NativeOrganizationResult,
    ProvisionNativeOrganizationCommand,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.capabilities import capability_definition
from request_engine.platform.security.platform_context import PlatformActorContext

pytestmark = [pytest.mark.postgres, pytest.mark.security, pytest.mark.invariant]

_V6_CONFIGURATION_CAPABILITIES = (
    "booking.read_supply",
    "catalog.read_configuration",
    "communications.read_configuration",
    "requests.create_definition",
    "requests.publish_definition_version",
    "requests.set_definition_active",
    "requests.read_definitions",
    "requests.read_inbox",
    "communications.configure",
    "requests.submit",
    "requests.read",
    "requests.cancel",
    "requests.party_override",
)
# v7 and v8 each append exactly one delegable operational capability.
_V7_V8_CAPABILITIES = ("queue.read_configuration", "staff.propose_invitation")
# v9 front-desk delta, written independently of the migration (reviewed oracle):
# every capability is required by a current Today-console/queue-setup/profile
# owner operation, all are operational and delegable, none is platform-plane.
_V9_FRONT_DESK_CAPABILITIES = (
    "queue.configure",
    "queue.list",
    "queue.staff_read",
    "queue.check_in",
    "queue.call_next",
    "queue.skip",
    "queue.mark_no_show",
    "queue.operator_select",
    "queue.recall_hold",
    "queue.release_recall_hold",
    "service_session.start",
    "service_session.complete",
    "appointments.confirm_attendance",
    "appointments.record_arrival_estimate",
    "organization.manage_profile",
)
# v10 appointment-note delta (migration 0003), reviewed independently: the only
# capability of the Booking owner command ``appointments_note_add``.
_V10_APPOINTMENT_NOTE_CAPABILITIES = ("appointments.annotate",)
_POST_V6_CAPABILITIES = (
    *_V7_V8_CAPABILITIES,
    *_V9_FRONT_DESK_CAPABILITIES,
    *_V10_APPOINTMENT_NOTE_CAPABILITIES,
)


def test_policy_manifest_matches_explicit_reviewed_authority(admin_conn: Connection[Any]) -> None:
    row = admin_conn.execute(
        "SELECT revision, grants FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v1'"
    ).fetchone()
    assert row is not None and row[0] == 1
    # Independent oracle: deliberately not derived from migration/runtime helpers.
    expected = {
        "tenant_control": {
            "agent.policy.read",
            "agent.manage_policy",
            "integration.provision",
            "integration.read",
            "integration.manage_authority",
            "integration.suspend",
            "delegation.create",
            "delegation.revoke",
        },
        "operational": {
            "organization.bootstrap",
            "catalog.manage",
            "booking.manage_supply",
            "discovery.manage",
            "onboarding.read",
            "business.get_info",
            "catalog.search_offerings",
            "catalog.get_offering_details",
            "parties.register",
            "parties.lookup",
            "appointments.find_slots",
            "appointments.book",
            "appointments.read",
            "appointments.cancel",
            "appointments.reschedule",
            "appointments.subject_override",
            "appointments.day_board",
        },
    }
    grants = row[1]
    assert len(grants) == 25
    assert {(g["authority_plane"], g["capability_key"], g["delegable"]) for g in grants} == {
        (plane, key, True) for plane, keys in expected.items() for key in keys
    }
    for grant in grants:
        definition = capability_definition(grant["capability_key"])
        assert definition is not None
        assert definition.authority_plane.value == grant["authority_plane"]


@pytest.mark.parametrize("role", ["request_engine_app", "request_engine_worker"])
def test_policy_catalog_is_not_runtime_table(admin_conn: Connection[Any], role: str) -> None:
    for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
        assert admin_conn.execute(
            "SELECT has_table_privilege(%s, 'request_engine.initial_controller_policies', %s)",
            (role, privilege),
        ).fetchone() == (False,)


@pytest.mark.parametrize(
    "policy",
    [
        "tenant-controller-v1",
        "tenant-controller-v2",
        "tenant-controller-v3",
        "tenant-controller-v4",
        "tenant-controller-v5",
        "tenant-controller-v6",
        "tenant-controller-v7",
        "tenant-controller-v8",
        "tenant-controller-v9",
        "tenant-controller-v10",
        "tenant-controller-v11",
        "tenant-controller-v12",
        "tenant-controller-v13",
        "tenant-controller-v14",
        "tenant-controller-v15",
        "tenant-controller-v16",
        "tenant-controller-v17",
        "tenant-controller-v18",
        "tenant-controller-v19",
        "tenant-controller-v20",
        "tenant-controller-v21",
    ],
)
def test_policy_is_immutable_and_unknown_selection_fails(
    admin_conn: Connection[Any], policy: str
) -> None:
    with pytest.raises(Error) as immutable_update, admin_conn.transaction():
        admin_conn.execute(
            "UPDATE request_engine.initial_controller_policies SET revision=2 WHERE policy_key=%s",
            (policy,),
        )
    assert immutable_update.value.sqlstate == "55000"
    with pytest.raises(Error) as immutable_delete, admin_conn.transaction():
        admin_conn.execute(
            "DELETE FROM request_engine.initial_controller_policies WHERE policy_key=%s",
            (policy,),
        )
    assert immutable_delete.value.sqlstate == "55000"
    with pytest.raises(Error) as rejected, admin_conn.transaction():
        admin_conn.execute("SET LOCAL ROLE request_platform_control")
        admin_conn.execute("SELECT request_platform.select_initial_controller_policy('future')")
    assert rejected.value.sqlstate == "22023"
    with admin_conn.transaction():
        admin_conn.execute("SET LOCAL ROLE request_platform_control")
        admin_conn.execute(
            "SELECT request_platform.select_initial_controller_policy('tenant-controller-v1')"
        )
        assert admin_conn.execute(
            "SELECT current_setting('request_engine.initial_controller_policy', true)"
        ).fetchone() == ("tenant-controller-v1",)
    assert admin_conn.execute(
        "SELECT NULLIF(current_setting('request_engine.initial_controller_policy', true), '')"
    ).fetchone() == (None,)


@pytest.mark.asyncio
@pytest.mark.concurrency
async def test_competing_creations_materialize_exactly_one_initial_policy(
    admin_conn: Connection[Any],
    pg_conninfo: str,
    command_session_factory: SessionFactory,
    platform_control_session_factory: SessionFactory,
) -> None:
    creator = platform_principal(admin_conn)
    platform_grant(
        admin_conn, principal_id=creator, capability="organization.provision", delegable=False
    )
    actor = PlatformActorContext(
        principal_id=creator,
        authority_revision=principal_revision(admin_conn, creator),
        capabilities=frozenset({"organization.provision"}),
    )
    authority_id = uuid4()
    admin_conn.execute(
        "INSERT INTO request_engine.identity_authorities(id, kind, issuer_or_environment) "
        "VALUES (%s, 'native', %s)",
        (authority_id, f"initial-policy-race-{uuid4().hex}"),
    )
    identity = await build_native_auth_runtime(
        command_session_factory
    ).service.enroll_password_identity(
        identity_authority_id=authority_id,
        login_handle="controller-race@example.test",
        password="initial controller concurrency password",
    )
    command = ProvisionNativeOrganizationCommand(
        organization_key="initial-policy-race",
        display_name="Concurrent Clinic",
        identity_authority_id=authority_id,
        native_identity_id=identity.native_identity_id,
        provenance_reference="initial-policy-race",
        idempotency_key="one-clinic",
    )
    commands = PostgresNativePlatformProvisioningCommands(platform_control_session_factory)
    locker = Connection[Any].connect(pg_conninfo)
    locker.execute("SELECT id FROM request_engine.principals WHERE id=%s FOR UPDATE", (creator,))
    tasks = [
        asyncio.create_task(commands.provision_native_organization(actor, command))
        for _ in range(2)
    ]
    try:
        deadline = asyncio.get_running_loop().time() + 10
        while True:
            waiting = admin_conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                "AND usename LIKE 're_platform_control_%%' AND wait_event_type='Lock'"
            ).fetchone()
            if waiting == (2,):
                break
            assert not any(task.done() for task in tasks), "creator lock was bypassed"
            assert asyncio.get_running_loop().time() < deadline, "both connections must contend"
            await asyncio.sleep(0.01)
    finally:
        locker.rollback()
        locker.close()
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)
    result = results[0]
    assert isinstance(result, NativeOrganizationResult), results
    assert results[1] == result
    assert admin_conn.execute("SELECT count(*) FROM request_engine.organizations").fetchone() == (
        1,
    )
    assert admin_conn.execute(
        "SELECT initial_controller_policy_key "
        "FROM request_engine.organization_root_provisioning_facts"
    ).fetchall() == [("tenant-controller-v21",)]
    assert admin_conn.execute(
        "SELECT count(*), count(DISTINCT capability_key) "
        "FROM request_engine.principal_authority_grants WHERE principal_id=%s AND status='active'",
        (result.controller_principal_id,),
    ).fetchone() == (148, 148)
    # The older staff-root trigger replaces seven non-delegable grants and
    # retains their revoked provenance; those are not duplicate active grants.
    assert admin_conn.execute(
        "SELECT count(*) FROM request_engine.principal_authority_grants "
        "WHERE principal_id=%s AND status='revoked'",
        (result.controller_principal_id,),
    ).fetchone() == (7,)
    assert admin_conn.execute(
        "SELECT count(*) FROM request_engine.principal_authority_grants "
        "WHERE principal_id=%s "
        "AND provenance_reference LIKE 'policy:tenant-controller-v21;root:%%' "
        "AND granted_by_principal_id=%s AND status='active'",
        (result.controller_principal_id, creator),
    ).fetchone() == (140,)


def test_v2_adds_only_explicit_agent_read(admin_conn: Connection[Any]) -> None:
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key, grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    v1 = policies["tenant-controller-v1"]
    v2 = policies["tenant-controller-v2"]
    assert v2 == [
        *v1,
        {
            "capability_key": "agent.read",
            "authority_plane": "tenant_control",
            "delegable": True,
        },
    ]
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v2'"
    ).fetchone() == (2,)
    definition = capability_definition("agent.read")
    assert definition is not None and definition.authority_plane.value == "tenant_control"


def test_v3_adds_only_explicit_self_authority_read(admin_conn: Connection[Any]) -> None:
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key, grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    assert policies["tenant-controller-v3"] == [
        *policies["tenant-controller-v2"],
        {
            "capability_key": "authority.read_self",
            "authority_plane": "operational",
            "delegable": True,
        },
    ]
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v3'"
    ).fetchone() == (3,)
    definition = capability_definition("authority.read_self")
    assert definition is not None and definition.authority_plane.value == "operational"


def test_v4_adds_only_explicit_controller_policy_upgrade(admin_conn: Connection[Any]) -> None:
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key, grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    assert policies["tenant-controller-v4"] == [
        *policies["tenant-controller-v3"],
        {
            "capability_key": "controller_policy_upgrade",
            "authority_plane": "tenant_control",
            "delegable": True,
        },
    ]
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v4'"
    ).fetchone() == (4,)
    definition = capability_definition("controller_policy_upgrade")
    assert definition is not None and definition.authority_plane.value == "tenant_control"


def test_v5_adds_only_explicit_resource_authority_inspection(admin_conn: Connection[Any]) -> None:
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key, grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    assert policies["tenant-controller-v5"] == [
        *policies["tenant-controller-v4"],
        {
            "capability_key": "authority.inspect_resource",
            "authority_plane": "operational",
            "delegable": True,
        },
    ]
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v5'"
    ).fetchone() == (5,)
    definition = capability_definition("authority.inspect_resource")
    assert definition is not None and definition.authority_plane.value == "operational"


def test_v6_adds_only_reviewed_configuration_operations(admin_conn: Connection[Any]) -> None:
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    assert policies["tenant-controller-v6"] == [
        *policies["tenant-controller-v5"],
        *[
            {"capability_key": key, "authority_plane": "operational", "delegable": True}
            for key in _V6_CONFIGURATION_CAPABILITIES
        ],
    ]
    for key in _V6_CONFIGURATION_CAPABILITIES:
        definition = capability_definition(key)
        assert definition is not None and definition.authority_plane.value == "operational"
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v6'"
    ).fetchone() == (6,)


@pytest.mark.parametrize(
    "prior_policy",
    [
        "tenant-controller-v3",
        "tenant-controller-v6",
        "tenant-controller-v7",
        "tenant-controller-v8",
        "tenant-controller-v9",
    ],
)
@pytest.mark.asyncio
async def test_http_fresh_v10_and_legacy_replay_never_upgrade_existing_authority(
    prior_policy: str,
    admin_conn: Connection[Any],
    command_session_factory: SessionFactory,
    platform_control_session_factory: SessionFactory,
) -> None:
    creator = platform_principal(admin_conn)
    platform_grant(
        admin_conn, principal_id=creator, capability="organization.provision", delegable=False
    )
    actor = PlatformActorContext(
        principal_id=creator,
        authority_revision=principal_revision(admin_conn, creator),
        capabilities=frozenset({"organization.provision"}),
    )
    authority_id = uuid4()
    admin_conn.execute(
        "INSERT INTO request_engine.identity_authorities(id,kind,issuer_or_environment) "
        "VALUES(%s,'native',%s)",
        (authority_id, f"v6-policy-{uuid4().hex}"),
    )
    identity = await build_native_auth_runtime(
        command_session_factory
    ).service.enroll_password_identity(
        identity_authority_id=authority_id,
        login_handle="v6-controller@example.test",
        password="explicit initial controller policy password",
    )
    before = admin_conn.execute(
        "SELECT policy_key,revision,grants FROM request_engine.initial_controller_policies "
        "WHERE revision<=6 ORDER BY revision"
    ).fetchall()

    class Resolver:
        async def resolve_platform_actor(self, request: Request) -> PlatformActorContext:
            return actor

    app = FastAPI()
    install_native_platform_provisioning_http(
        app,
        session_factory=platform_control_session_factory,
        actor_resolver=Resolver(),
        native_authority_id=authority_id,
    )
    headers = {"Idempotency-Key": "fresh-v6"}
    body = {
        "organization_key": "v6-fresh",
        "display_name": "V6 Fresh",
        "controller_native_identity_id": str(identity.native_identity_id),
        "provenance_reference": "v6-fresh-policy-proof",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        original = await client.post("/v1/platform/organizations", json=body, headers=headers)
        assert original.status_code == 201, original.text
        principal = UUID(original.json()["controller_principal_id"])
        new_grants = admin_conn.execute(
            "SELECT capability_key,authority_plane,delegable "
            "FROM request_engine.principal_authority_grants "
            "WHERE principal_id=%s AND capability_key=ANY(%s) AND status='active'",
            (principal, [*_V6_CONFIGURATION_CAPABILITIES, *_POST_V6_CAPABILITIES]),
        ).fetchall()
        assert set(new_grants) == {
            (key, "operational", True)
            for key in (*_V6_CONFIGURATION_CAPABILITIES, *_POST_V6_CAPABILITIES)
        }
        admin_conn.execute(
            "UPDATE request_engine.principal_authority_grants SET status='revoked', "
            "revision=revision+1,revoked_at=clock_timestamp(),revoked_by_principal_id=principal_id "
            "WHERE principal_id=%s AND capability_key='queue.read_configuration'",
            (principal,),
        )
        replay = await client.post("/v1/platform/organizations", json=body, headers=headers)
        assert replay.status_code == 201 and replay.json() == original.json()
        assert admin_conn.execute(
            "SELECT count(*) FROM request_engine.principal_authority_grants "
            "WHERE principal_id=%s AND capability_key='queue.read_configuration' "
            "AND status='active'",
            (principal,),
        ).fetchone() == (0,)

    @dataclass(frozen=True, slots=True)
    class PriorDeploymentCommand(ProvisionNativeOrganizationCommand):
        # Same owner command with the earlier deployment's server-selected default.
        # This creates a historical-policy precondition on current HEAD; it is
        # not proof of a physical migration or of native authentication.
        initial_controller_policy: str = field(default=prior_policy, init=False)

    current_command = ProvisionNativeOrganizationCommand(
        organization_key="v3-existing",
        display_name="Existing V3",
        identity_authority_id=authority_id,
        native_identity_id=identity.native_identity_id,
        provenance_reference="old-root-proof",
        idempotency_key="old-v3-root",
    )
    commands = PostgresNativePlatformProvisioningCommands(platform_control_session_factory)
    prior_command = PriorDeploymentCommand(
        organization_key=current_command.organization_key,
        display_name=current_command.display_name,
        identity_authority_id=current_command.identity_authority_id,
        native_identity_id=current_command.native_identity_id,
        provenance_reference=current_command.provenance_reference,
        idempotency_key=current_command.idempotency_key,
    )
    prior = await commands.provision_native_organization(actor, prior_command)

    def prior_snapshot() -> tuple[object, ...]:
        return (
            principal_revision(admin_conn, prior.controller_principal_id),
            admin_conn.execute(
                "SELECT id,capability_key,status,revision,delegable "
                "FROM request_engine.principal_authority_grants WHERE principal_id=%s ORDER BY id",
                (prior.controller_principal_id,),
            ).fetchall(),
            admin_conn.execute(
                "SELECT row_to_json(fact) "
                "FROM request_engine.organization_root_provisioning_facts fact "
                "WHERE organization_id=%s",
                (prior.organization_id,),
            ).fetchall(),
            admin_conn.execute(
                "SELECT count(*) FROM request_engine.audit_records WHERE organization_id=%s",
                (prior.organization_id,),
            ).fetchone(),
        )

    prior_state = prior_snapshot()
    current_replay = await commands.provision_native_organization(actor, current_command)
    assert current_replay == prior
    assert prior_snapshot() == prior_state
    assert admin_conn.execute(
        "SELECT initial_controller_policy_key "
        "FROM request_engine.organization_root_provisioning_facts "
        "WHERE organization_id=%s",
        (prior.organization_id,),
    ).fetchone() == (prior_policy,)
    assert admin_conn.execute(
        "SELECT count(*) FROM request_engine.principal_authority_grants "
        "WHERE principal_id=%s AND capability_key=ANY(%s) AND status='active'",
        (
            prior.controller_principal_id,
            {
                "tenant-controller-v3": list(_V6_CONFIGURATION_CAPABILITIES),
                "tenant-controller-v6": list(_POST_V6_CAPABILITIES),
                "tenant-controller-v7": ["staff.propose_invitation"],
                "tenant-controller-v8": list(
                    (*_V9_FRONT_DESK_CAPABILITIES, *_V10_APPOINTMENT_NOTE_CAPABILITIES)
                ),
                "tenant-controller-v9": list(_V10_APPOINTMENT_NOTE_CAPABILITIES),
            }[prior_policy],
        ),
    ).fetchone() == (0,)
    assert (
        admin_conn.execute(
            "SELECT policy_key,revision,grants FROM request_engine.initial_controller_policies "
            "WHERE revision<=6 ORDER BY revision"
        ).fetchall()
        == before
    )


def test_v7_adds_only_explicit_queue_configuration_read(admin_conn: Connection[Any]) -> None:
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    assert policies["tenant-controller-v7"] == [
        *policies["tenant-controller-v6"],
        {
            "capability_key": "queue.read_configuration",
            "authority_plane": "operational",
            "delegable": True,
        },
    ]
    assert len(policies["tenant-controller-v6"]) == 42
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v7'"
    ).fetchone() == (7,)
    definition = capability_definition("queue.read_configuration")
    assert definition is not None and definition.authority_plane.value == "operational"


def test_v8_adds_only_delegable_staff_invitation_proposal(admin_conn: Connection[Any]) -> None:
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    assert policies["tenant-controller-v8"] == [
        *policies["tenant-controller-v7"],
        {
            "capability_key": "staff.propose_invitation",
            "authority_plane": "operational",
            "delegable": True,
        },
    ]
    assert len(policies["tenant-controller-v7"]) == 43
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v8'"
    ).fetchone() == (8,)
    definition = capability_definition("staff.propose_invitation")
    assert definition is not None and definition.authority_plane.value == "operational"
    # The proposal capability never carries invitation authority itself.
    assert all(
        grant["capability_key"] != "staff.invite" or grant["authority_plane"] == "tenant_control"
        for grant in policies["tenant-controller-v8"]
    )


def test_v9_adds_only_reviewed_front_desk_operations(admin_conn: Connection[Any]) -> None:
    # Catches: a dropped/extra/reordered v9 key, a non-delegable or wrong-plane
    # grant, an edited v8 manifest, and any platform-plane capability in v9.
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    assert policies["tenant-controller-v9"] == [
        *policies["tenant-controller-v8"],
        *[
            {"capability_key": key, "authority_plane": "operational", "delegable": True}
            for key in _V9_FRONT_DESK_CAPABILITIES
        ],
    ]
    assert len(policies["tenant-controller-v8"]) == 44
    assert len(policies["tenant-controller-v9"]) == 59
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v9'"
    ).fetchone() == (9,)
    for key in _V9_FRONT_DESK_CAPABILITIES:
        definition = capability_definition(key)
        assert definition is not None and definition.authority_plane.value == "operational"
        assert definition.runtime_available
    assert not any(g["authority_plane"] == "platform" for g in policies["tenant-controller-v9"])


def test_v10_adds_only_delegable_appointment_annotation(admin_conn: Connection[Any]) -> None:
    # Catches: a missing/extra/reordered v10 key, a non-delegable or wrong-plane
    # grant, an edited v9 manifest, and any platform-plane capability in v10.
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    assert policies["tenant-controller-v10"] == [
        *policies["tenant-controller-v9"],
        *[
            {"capability_key": key, "authority_plane": "operational", "delegable": True}
            for key in _V10_APPOINTMENT_NOTE_CAPABILITIES
        ],
    ]
    assert len(policies["tenant-controller-v9"]) == 59
    assert len(policies["tenant-controller-v10"]) == 60
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v10'"
    ).fetchone() == (10,)
    for key in _V10_APPOINTMENT_NOTE_CAPABILITIES:
        definition = capability_definition(key)
        assert definition is not None and definition.authority_plane.value == "operational"
        assert definition.runtime_available
    assert not any(g["authority_plane"] == "platform" for g in policies["tenant-controller-v10"])


def test_v11_adds_exactly_the_reviewed_routine_staff_authority(
    admin_conn: Connection[Any],
) -> None:
    # Catches: a missing/extra v11 key (e.g. parties.rename dropped again), a
    # non-delegable or wrong-plane grant, an edited v10 manifest, platform authority,
    # and drift between the immutable manifest and the reviewed coverage oracle.
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    v10 = policies["tenant-controller-v10"]
    v11 = policies["tenant-controller-v11"]
    assert v11[: len(v10)] == v10
    added = v11[len(v10) :]
    assert {g["capability_key"] for g in added} == V11_ADDED
    assert len(added) == len(V11_ADDED) == 44
    assert len(v11) == 104
    assert {g["capability_key"] for g in v10} == V10_GRANTS
    assert {g["capability_key"] for g in v11} == V10_GRANTS | V11_ADDED
    for grant in added:
        assert grant["delegable"] is True
        definition = capability_definition(grant["capability_key"])
        assert definition is not None and definition.runtime_available
        assert definition.authority_plane.value == grant["authority_plane"]
        assert grant["authority_plane"] != "platform"
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v11'"
    ).fetchone() == (11,)


def test_v12_adds_exactly_the_reviewed_third_party_authority(
    admin_conn: Connection[Any],
) -> None:
    # Catches: a missing/extra v12 key (e.g. the guardian registration or the sender
    # attestation the agent needs instead of the override), a non-delegable grant, an
    # edited v11 manifest, platform authority, and drift from the reviewed oracle.
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    v11 = policies["tenant-controller-v11"]
    v12 = policies["tenant-controller-v12"]
    assert v12[: len(v11)] == v11
    added = v12[len(v11) :]
    assert {g["capability_key"] for g in added} == V12_ADDED
    assert len(added) == len(V12_ADDED) == 6
    assert {g["capability_key"] for g in v12} == V10_GRANTS | V11_ADDED | V12_ADDED
    assert "appointments.subject_override" in {g["capability_key"] for g in v12}
    for grant in added:
        assert grant["delegable"] is True
        definition = capability_definition(grant["capability_key"])
        assert definition is not None
        # channels.attest_inbound_contact is a header permission, not an HTTP operation.
        assert definition.runtime_available or grant["capability_key"] == (
            "channels.attest_inbound_contact"
        )
        assert definition.authority_plane.value == grant["authority_plane"] == "operational"
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v12'"
    ).fetchone() == (12,)


def test_v13_adds_exactly_the_reviewed_subject_profile_and_intake_authority(
    admin_conn: Connection[Any],
) -> None:
    # Catches: a missing/extra v13 key (the patient's own consent to reuse their data, or
    # the one-time intake link), a non-delegable grant, an edited v12 manifest, platform
    # authority, and drift from the reviewed oracle.
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    v12 = policies["tenant-controller-v12"]
    v13 = policies["tenant-controller-v13"]
    assert v13[: len(v12)] == v12
    added = v13[len(v12) :]
    assert {g["capability_key"] for g in added} == V13_ADDED
    assert len(added) == len(V13_ADDED) == 3
    assert {g["capability_key"] for g in v13} == V10_GRANTS | V11_ADDED | V12_ADDED | V13_ADDED
    for grant in added:
        assert grant["delegable"] is True
        definition = capability_definition(grant["capability_key"])
        assert definition is not None
        assert definition.runtime_available
        assert definition.authority_plane.value == grant["authority_plane"] == "operational"
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v13'"
    ).fetchone() == (13,)


def test_v14_adds_exactly_the_reviewed_subject_change_and_closure_offer_authority(
    admin_conn: Connection[Any],
) -> None:
    # Catches: a missing/extra v14 key («cita de otra persona», closure offers), a
    # non-delegable grant, an edited v13 manifest, platform authority, and drift from
    # the reviewed oracle.
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    v13 = policies["tenant-controller-v13"]
    v14 = policies["tenant-controller-v14"]
    assert v14[: len(v13)] == v13
    added = v14[len(v13) :]
    assert {g["capability_key"] for g in added} == V14_ADDED
    assert len(added) == len(V14_ADDED) == 4
    assert {g["capability_key"] for g in v14} == (
        V10_GRANTS | V11_ADDED | V12_ADDED | V13_ADDED | V14_ADDED
    )
    for grant in added:
        assert grant["delegable"] is True
        definition = capability_definition(grant["capability_key"])
        assert definition is not None
        assert definition.runtime_available
        assert definition.authority_plane.value == grant["authority_plane"] == "operational"
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v14'"
    ).fetchone() == (14,)


def test_v15_adds_exactly_the_reviewed_queue_turn_authority(
    admin_conn: Connection[Any],
) -> None:
    # Catches: a missing/extra v15 key (queue turns by WhatsApp, turn policy), a
    # non-delegable grant, an edited v14 manifest, platform authority, and drift from the
    # reviewed oracle.
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    v14 = policies["tenant-controller-v14"]
    v15 = policies["tenant-controller-v15"]
    assert v15[: len(v14)] == v14
    added = v15[len(v14) :]
    assert {g["capability_key"] for g in added} == V15_ADDED
    assert len(added) == len(V15_ADDED) == 6
    assert {g["capability_key"] for g in v15} == (
        V10_GRANTS | V11_ADDED | V12_ADDED | V13_ADDED | V14_ADDED | V15_ADDED
    )
    for grant in added:
        assert grant["delegable"] is True
        definition = capability_definition(grant["capability_key"])
        assert definition is not None
        assert definition.runtime_available
        assert definition.authority_plane.value == grant["authority_plane"] == "operational"
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v15'"
    ).fetchone() == (15,)


def test_v16_adds_exactly_the_reviewed_queue_order_authority(
    admin_conn: Connection[Any],
) -> None:
    # Catches: a missing/extra v16 key (desk placement, priority kinds), a non-delegable
    # grant, an edited v15 manifest, platform authority, and drift from the oracle.
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    v15 = policies["tenant-controller-v15"]
    v16 = policies["tenant-controller-v16"]
    assert v16[: len(v15)] == v15
    added = v16[len(v15) :]
    assert {g["capability_key"] for g in added} == V16_ADDED
    assert len(added) == len(V16_ADDED) == 2
    assert {g["capability_key"] for g in v16} == (
        V10_GRANTS | V11_ADDED | V12_ADDED | V13_ADDED | V14_ADDED | V15_ADDED | V16_ADDED
    )
    for grant in added:
        assert grant["delegable"] is True
        definition = capability_definition(grant["capability_key"])
        assert definition is not None
        assert definition.runtime_available
        assert definition.authority_plane.value == grant["authority_plane"] == "operational"
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v16'"
    ).fetchone() == (16,)


def test_v17_adds_exactly_the_reviewed_queue_return_authority(
    admin_conn: Connection[Any],
) -> None:
    # Catches: a missing/extra v17 key (return a called turn to waiting), a non-delegable
    # grant, an edited v16 manifest, platform authority, and drift from the oracle.
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    v16 = policies["tenant-controller-v16"]
    v17 = policies["tenant-controller-v17"]
    assert v17[: len(v16)] == v16
    added = v17[len(v16) :]
    assert {g["capability_key"] for g in added} == V17_ADDED
    assert len(added) == len(V17_ADDED) == 1
    assert {g["capability_key"] for g in v17} == (
        V10_GRANTS
        | V11_ADDED
        | V12_ADDED
        | V13_ADDED
        | V14_ADDED
        | V15_ADDED
        | V16_ADDED
        | V17_ADDED
    )
    for grant in added:
        assert grant["delegable"] is True
        definition = capability_definition(grant["capability_key"])
        assert definition is not None
        assert definition.runtime_available
        assert definition.authority_plane.value == grant["authority_plane"] == "operational"
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v17'"
    ).fetchone() == (17,)


def test_v18_adds_exactly_the_reviewed_receivables_authority(
    admin_conn: Connection[Any],
) -> None:
    # Catches: a missing/extra v18 key (receivables), a non-delegable grant, an edited
    # v17 manifest, platform authority, and drift from the oracle.
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    v17 = policies["tenant-controller-v17"]
    v18 = policies["tenant-controller-v18"]
    assert v18[: len(v17)] == v17
    added = v18[len(v17) :]
    assert {g["capability_key"] for g in added} == V18_ADDED
    assert len(added) == len(V18_ADDED) == 5
    assert len(v18) == 131
    for grant in added:
        assert grant["delegable"] is True
        definition = capability_definition(grant["capability_key"])
        assert definition is not None
        assert definition.runtime_available
        assert definition.authority_plane.value == grant["authority_plane"] == "operational"
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v18'"
    ).fetchone() == (18,)


def test_v19_adds_exactly_the_reviewed_notification_preference_authority(
    admin_conn: Connection[Any],
) -> None:
    # Catches: a missing/extra v19 key (notification preferences), a non-delegable
    # grant, an edited v18 manifest, platform authority, and drift from the oracle.
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    v18 = policies["tenant-controller-v18"]
    v19 = policies["tenant-controller-v19"]
    assert v19[: len(v18)] == v18
    added = v19[len(v18) :]
    assert {g["capability_key"] for g in added} == V19_ADDED
    assert len(added) == len(V19_ADDED) == 4
    assert len(v19) == 135
    for grant in added:
        assert grant["delegable"] is True
        definition = capability_definition(grant["capability_key"])
        assert definition is not None
        assert definition.runtime_available
        assert definition.authority_plane.value == grant["authority_plane"] == "operational"
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v19'"
    ).fetchone() == (19,)


def test_v20_adds_exactly_the_reviewed_complete_queue_authority(
    admin_conn: Connection[Any],
) -> None:
    # Catches: a missing/extra v20 key (the complete arrival-order queue, ADR 0030), a
    # non-delegable grant, an edited v19 manifest, platform authority, and drift from
    # the oracle.
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    v19 = policies["tenant-controller-v19"]
    v20 = policies["tenant-controller-v20"]
    assert v20[: len(v19)] == v19
    added = v20[len(v19) :]
    assert {g["capability_key"] for g in added} == V20_ADDED
    assert len(added) == len(V20_ADDED) == 4
    assert len(v20) == 139
    for grant in added:
        assert grant["delegable"] is True
        definition = capability_definition(grant["capability_key"])
        assert definition is not None
        assert definition.runtime_available
        assert definition.authority_plane.value == grant["authority_plane"] == "operational"
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v20'"
    ).fetchone() == (20,)


def test_v21_adds_exactly_the_reviewed_display_read(
    admin_conn: Connection[Any],
) -> None:
    # Catches: a missing/extra v21 key (the waiting-room screen read), a non-delegable
    # grant (the owner could not hand it to the screen's integration), an edited v20
    # manifest, platform authority, and drift from the oracle.
    policies = dict(
        admin_conn.execute(
            "SELECT policy_key,grants FROM request_engine.initial_controller_policies"
        ).fetchall()
    )
    v20 = policies["tenant-controller-v20"]
    v21 = policies["tenant-controller-v21"]
    assert v21[: len(v20)] == v20
    added = v21[len(v20) :]
    assert {g["capability_key"] for g in added} == V21_ADDED == {"queue.display_read"}
    assert len(v21) == 140
    for grant in added:
        assert grant["delegable"] is True
        definition = capability_definition(grant["capability_key"])
        assert definition is not None
        assert definition.runtime_available
        assert definition.authority_plane.value == grant["authority_plane"] == "operational"
    assert admin_conn.execute(
        "SELECT revision FROM request_engine.initial_controller_policies "
        "WHERE policy_key='tenant-controller-v21'"
    ).fetchone() == (21,)
