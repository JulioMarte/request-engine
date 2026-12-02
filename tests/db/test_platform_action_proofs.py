"""Platform-scope action proofs on real PostgreSQL 18 (INV-PLATFORM-ACTION-PROOF-001, ADR 0024).

Plausible defects caught: a platform challenge created for a tenant principal, an
unbound platform principal or a non-``platform.*`` kind; a proof row whose scope does not
match its kind; a platform proof consumed twice (sequentially or concurrently), for
another action, session or principal, or after expiry; a mismatch that burns the proof;
a tenant proof accepted by the platform consumer or a platform proof accepted by the
tenant consumer (SQL NULL semantics on the organization); runtime roles reaching the
other plane's consumer; and the account invitation phone being updatable by the
control definer. Issued-proof rows are preconditions seeded by the schema owner;
issuance itself (WebAuthn) is proven over HTTP in tests/e2e/test_platform_action_proof_http.py.
"""

import hashlib
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from platform_provisioning_support import platform_grant, platform_principal
from psycopg import Connection
from test_staff_membership_lifecycle import provision_staff_root

pytestmark = [pytest.mark.postgres, pytest.mark.security, pytest.mark.adversarial]
PgConnection = Connection[Any]
_PLATFORM_KIND = "platform.account_invite"
_TENANT_KIND = "staff.manage_authority"


@dataclass(frozen=True)
class _World:
    organization_id: UUID
    tenant_principal_id: UUID
    platform_principal_id: UUID
    identity_id: UUID
    authority_id: UUID
    session_id: UUID
    credential_row: UUID


@dataclass(frozen=True)
class _Proof:
    proof_id: UUID
    secret_digest: bytes
    action_digest: bytes
    kind: str


def _session(conn: PgConnection, identity_id: UUID) -> UUID:
    session_id = uuid4()
    conn.execute(
        "INSERT INTO request_engine.native_sessions (id, native_identity_id, "
        "password_credential_id, token_digest, token_fingerprint, session_epoch, expires_at) "
        "SELECT %s, i.id, c.id, %s, %s, i.session_epoch, clock_timestamp() + interval '1 hour' "
        "FROM request_engine.native_identities i JOIN request_engine.native_credentials c "
        "ON c.native_identity_id = i.id WHERE i.id = %s LIMIT 1",
        (session_id, secrets.token_bytes(32), "0" * 16, identity_id),
    )
    return session_id


def _world(conn: PgConnection, *, bind_platform: bool = True) -> _World:
    """One human: tenant controller of a business and (when bound) a platform owner."""

    org, _party, tenant_principal, binding, _provisioner = provision_staff_root(conn)
    row = conn.execute(
        "SELECT b.subject_id::uuid, b.identity_authority_id FROM request_engine.identity_bindings b"
        " WHERE b.id = %s",
        (binding,),
    ).fetchone()
    assert row is not None
    identity_id, authority_id = row
    platform = platform_principal(conn)
    platform_grant(
        conn, principal_id=platform, capability="organization.provision", delegable=False
    )
    if bind_platform:
        conn.execute(
            "INSERT INTO request_engine.identity_bindings (principal_id, principal_plane,"
            " identity_authority_id, subject_id, status) VALUES (%s,'platform',%s,%s,'active')",
            (platform, authority_id, str(identity_id)),
        )
    credential_row = uuid4()
    conn.execute(
        "INSERT INTO request_engine.webauthn_credentials (id, native_identity_id, credential_id,"
        " public_key, aaguid) VALUES (%s, %s, %s, %s, %s)",
        (credential_row, identity_id, secrets.token_bytes(32), b"k", "0" * 32),
    )
    return _World(
        org,
        tenant_principal,
        platform,
        identity_id,
        authority_id,
        _session(conn, identity_id),
        credential_row,
    )


def _issue(
    conn: PgConnection, world: _World, *, platform: bool = True, ttl: str = "100 seconds"
) -> _Proof:
    proof = _Proof(
        uuid4(),
        secrets.token_bytes(32),
        secrets.token_bytes(32),
        _PLATFORM_KIND if platform else _TENANT_KIND,
    )
    conn.execute(
        "INSERT INTO request_engine.webauthn_action_proofs (id, native_identity_id, session_id,"
        " organization_id, principal_id, action_kind, action_digest, challenge_digest, status,"
        " challenge_expires_at, credential_row_id, proof_digest, issued_at, proof_expires_at)"
        " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'issued', clock_timestamp() + interval '60 seconds',"
        " %s,%s,clock_timestamp(), clock_timestamp() + %s::interval)",
        (
            proof.proof_id,
            world.identity_id,
            world.session_id,
            None if platform else world.organization_id,
            world.platform_principal_id if platform else world.tenant_principal_id,
            proof.kind,
            proof.action_digest,
            secrets.token_bytes(32),
            world.credential_row,
            proof.secret_digest,
            ttl,
        ),
    )
    return proof


def _bind_platform(
    conn: PgConnection, world: _World, *, session: UUID | None = None, principal: UUID | None = None
) -> None:
    conn.execute(
        "SELECT set_config('request_engine.authenticated_principal_id', %s, true),"
        " set_config('request_engine.authentication_method', 'native_session', true),"
        " set_config('request_engine.credential_id', %s, true)",
        (str(principal or world.platform_principal_id), str(session or world.session_id)),
    )


def _platform_sqlstate(
    conn: PgConnection,
    world: _World,
    proof: _Proof,
    *,
    digest: bytes | None = None,
    kind: str = _PLATFORM_KIND,
    **binding: Any,
) -> str | None:
    try:
        with conn.transaction():
            _bind_platform(conn, world, **binding)
            row = conn.execute(
                "SELECT * FROM request_platform.consume_webauthn_action_proof("
                "%s,%s,%s,%s,'db-platform-proof')",
                (proof.proof_id, proof.secret_digest, kind, digest or proof.action_digest),
            ).fetchone()
            assert row is not None and row[0] == proof.proof_id
    except psycopg.Error as exc:
        return exc.sqlstate
    return None


def _status(admin: PgConnection, proof: _Proof) -> str:
    row = admin.execute(
        "SELECT status FROM request_engine.webauthn_action_proofs WHERE id = %s", (proof.proof_id,)
    ).fetchone()
    assert row is not None
    return str(row[0])


def test_platform_challenge_only_for_a_bound_human_platform_principal(
    admin_conn: PgConnection, app_role_conn: PgConnection
) -> None:
    world = _world(admin_conn)
    unbound = _world(admin_conn, bind_platform=False)

    def create(target: _World, principal: UUID, kind: str = _PLATFORM_KIND) -> bool:
        with app_role_conn.transaction():
            row = app_role_conn.execute(
                "SELECT request_auth.create_webauthn_platform_action_challenge("
                "%s,%s,%s,%s,%s,%s,%s,clock_timestamp() + interval '60 seconds')",
                (
                    uuid4(),
                    target.session_id,
                    target.identity_id,
                    principal,
                    kind,
                    secrets.token_bytes(32),
                    secrets.token_bytes(32),
                ),
            ).fetchone()
        assert row is not None
        return bool(row[0])

    assert create(world, world.tenant_principal_id) is False
    assert create(world, world.platform_principal_id, kind=_TENANT_KIND) is False
    assert create(unbound, unbound.platform_principal_id) is False
    # Another human's platform principal is not this session's to approve for.
    assert create(world, unbound.platform_principal_id) is False
    assert create(world, world.platform_principal_id) is True
    assert admin_conn.execute(
        "SELECT organization_id, principal_id, status FROM request_engine.webauthn_action_proofs"
        " WHERE session_id = %s",
        (world.session_id,),
    ).fetchall() == [(None, world.platform_principal_id, "pending")]


def test_scope_is_tied_to_kind_by_the_table(admin_conn: PgConnection) -> None:
    world = _world(admin_conn)
    for organization, kind in ((None, _TENANT_KIND), (world.organization_id, _PLATFORM_KIND)):
        with pytest.raises(psycopg.errors.CheckViolation), admin_conn.transaction():
            admin_conn.execute(
                "INSERT INTO request_engine.webauthn_action_proofs (id, native_identity_id,"
                " session_id, organization_id, principal_id, action_kind, action_digest,"
                " challenge_digest, challenge_expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,"
                " clock_timestamp() + interval '60 seconds')",
                (
                    uuid4(),
                    world.identity_id,
                    world.session_id,
                    organization,
                    world.tenant_principal_id if organization else world.platform_principal_id,
                    kind,
                    secrets.token_bytes(32),
                    secrets.token_bytes(32),
                ),
            )


def test_platform_proof_consumed_once_and_only_for_its_action_session_and_principal(
    admin_conn: PgConnection, platform_control_conn_factory: Callable[[], PgConnection]
) -> None:
    control = platform_control_conn_factory()
    world = _world(admin_conn)
    proof = _issue(admin_conn, world)
    other_session = _session(admin_conn, world.identity_id)
    other_platform = platform_principal(admin_conn)

    assert (
        _platform_sqlstate(control, world, proof, digest=hashlib.sha256(b"x").digest()) == "RAP02"
    )
    assert _platform_sqlstate(control, world, proof, session=other_session) == "RAP01"
    assert _platform_sqlstate(control, world, proof, principal=other_platform) == "RAP01"
    # A tenant kind can never be consumed through the platform consumer.
    assert _platform_sqlstate(control, world, proof, kind=_TENANT_KIND) == "RAP01"
    assert _status(admin_conn, proof) == "issued"
    assert _platform_sqlstate(control, world, proof) is None
    assert _status(admin_conn, proof) == "consumed"
    assert _platform_sqlstate(control, world, proof) == "RAP01"


def test_expired_platform_proof_is_rejected(
    admin_conn: PgConnection, platform_control_conn_factory: Callable[[], PgConnection]
) -> None:
    control = platform_control_conn_factory()
    world = _world(admin_conn)
    proof = _issue(admin_conn, world, ttl="1 second")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        expired = admin_conn.execute(
            "SELECT proof_expires_at <= clock_timestamp() FROM"
            " request_engine.webauthn_action_proofs WHERE id = %s",
            (proof.proof_id,),
        ).fetchone()
        if expired == (True,):
            break
        time.sleep(0.1)
    assert _platform_sqlstate(control, world, proof) == "RAP01"
    assert _status(admin_conn, proof) == "issued"


def test_scopes_never_cross_between_consumers(
    admin_conn: PgConnection,
    app_role_conn: PgConnection,
    platform_control_conn_factory: Callable[[], PgConnection],
) -> None:
    control = platform_control_conn_factory()
    world = _world(admin_conn)
    tenant_proof = _issue(admin_conn, world, platform=False)
    platform_proof = _issue(admin_conn, world)

    # Tenant proof at the platform consumer, even claiming the tenant principal.
    assert (
        _platform_sqlstate(
            control, world, tenant_proof, kind=_TENANT_KIND, principal=world.tenant_principal_id
        )
        == "RAP01"
    )
    assert _platform_sqlstate(
        control, world, tenant_proof, principal=world.tenant_principal_id
    ) in {
        "RAP01",
        "RAP02",
    }
    # Platform proof at the tenant consumer, even claiming the platform principal in a tenant.
    for kind in (_PLATFORM_KIND, _TENANT_KIND):
        with pytest.raises(psycopg.Error) as raised, app_role_conn.transaction():
            app_role_conn.execute(
                "SELECT set_config('request_engine.organization_id', %s, true),"
                " set_config('request_engine.authenticated_principal_id', %s, true),"
                " set_config('request_engine.authentication_method', 'native_session', true),"
                " set_config('request_engine.credential_id', %s, true)",
                (
                    str(world.organization_id),
                    str(world.platform_principal_id),
                    str(world.session_id),
                ),
            )
            app_role_conn.execute(
                "SELECT * FROM request_cmd.consume_webauthn_action_proof(%s,%s,%s,%s,'x')",
                (
                    platform_proof.proof_id,
                    platform_proof.secret_digest,
                    kind,
                    platform_proof.action_digest,
                ),
            )
        assert raised.value.sqlstate == "RAP01"
    assert _status(admin_conn, tenant_proof) == "issued"
    assert _status(admin_conn, platform_proof) == "issued"
    # Each runtime login reaches only its own plane's consumer.
    for role, function, expected in (
        ("request_engine_app", "request_platform.consume_webauthn_action_proof", False),
        ("request_platform_control", "request_cmd.consume_webauthn_action_proof", False),
        ("request_platform_control", "request_platform.consume_webauthn_action_proof", True),
        ("request_engine_app", "request_auth.create_webauthn_platform_action_challenge", True),
        (
            "request_platform_control",
            "request_auth.create_webauthn_platform_action_challenge",
            False,
        ),
        ("public", "request_platform.consume_webauthn_action_proof", False),
    ):
        signature = (
            f"{function}(uuid,uuid,uuid,uuid,text,bytea,bytea,timestamp with time zone)"
            if function.endswith("challenge")
            else f"{function}(uuid,bytea,text,bytea,text)"
        )
        assert admin_conn.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, signature)
        ).fetchone() == (expected,), (role, signature)


def test_two_concurrent_platform_consumptions_have_exactly_one_winner(
    admin_conn: PgConnection, platform_control_conn_factory: Callable[[], PgConnection]
) -> None:
    world = _world(admin_conn)
    proof = _issue(admin_conn, world)
    first, second = platform_control_conn_factory(), platform_control_conn_factory()
    pid_row = second.execute("SELECT pg_backend_pid()").fetchone()
    assert pid_row is not None
    second_pid = int(pid_row[0])
    second.commit()
    outcome: dict[str, str | None] = {}

    with first.transaction():
        _bind_platform(first, world)
        first.execute(
            "SELECT * FROM request_platform.consume_webauthn_action_proof(%s,%s,%s,%s,'one')",
            (proof.proof_id, proof.secret_digest, _PLATFORM_KIND, proof.action_digest),
        )

        def contender() -> None:
            outcome["second"] = _platform_sqlstate(second, world, proof)

        thread = threading.Thread(target=contender)
        thread.start()
        deadline = time.monotonic() + 10
        waiting: tuple[Any, ...] | None = None
        while time.monotonic() < deadline:
            waiting = admin_conn.execute(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (second_pid,)
            ).fetchone()
            if waiting == ("Lock",):
                break
            time.sleep(0.05)
        assert waiting == ("Lock",)
    thread.join(timeout=10)
    assert outcome == {"second": "RAP01"}
    assert _status(admin_conn, proof) == "consumed"


def test_account_invitation_phone_is_not_updatable_by_the_control_definer(
    admin_conn: PgConnection,
) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege), admin_conn.transaction():
        admin_conn.execute("SET LOCAL ROLE request_platform_control_definer")
        admin_conn.execute(
            "UPDATE request_engine.account_invitations SET recipient_phone_e164 = '+18095550100'"
        )
    with pytest.raises(psycopg.errors.CheckViolation), admin_conn.transaction():
        admin_conn.execute(
            "INSERT INTO request_engine.account_invitations (id, token_digest, token_fingerprint,"
            " delivery_channel, max_organizations, invited_by_principal_id, provenance_reference,"
            " idempotency_key_digest, intent_digest, expires_at, recipient_phone_e164)"
            " VALUES (%s, %s, %s, 'shared_code', 1, %s, 'p', %s, %s,"
            " clock_timestamp() + interval '1 day', '809-555')",
            (
                uuid4(),
                secrets.token_bytes(32),
                "0" * 16,
                platform_principal(admin_conn),
                "a" * 64,
                "b" * 64,
            ),
        )
