"""Action-proof consumption on the real application role (INV-STAFF-ACTION-PROOF-001, ADR 0023).

Plausible defects caught: a proof consumed twice (sequentially or by two concurrent
transactions), a proof accepted for another action, organization, principal or native
session, an expired proof accepted, a mismatch that still burns the proof, and runtime
roles reading the proof table directly. The issued-proof row is a precondition seeded
by the schema owner; issuance itself (WebAuthn) is proven over HTTP in
tests/e2e/test_staff_action_proof_http.py.
"""

import hashlib
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import Connection
from test_staff_membership_lifecycle import provision_staff_root

pytestmark = [pytest.mark.postgres, pytest.mark.security, pytest.mark.adversarial]
PgConnection = Connection[Any]
_KIND = "staff.manage_authority"


@dataclass(frozen=True)
class _World:
    organization_id: UUID
    principal_id: UUID
    identity_id: UUID
    session_id: UUID


@dataclass(frozen=True)
class _Proof:
    proof_id: UUID
    secret_digest: bytes
    action_digest: bytes


def _world(conn: PgConnection) -> _World:
    org, _party, principal, binding, _provisioner = provision_staff_root(conn)
    row = conn.execute(
        "SELECT b.subject_id::uuid, c.id FROM request_engine.identity_bindings b "
        "JOIN request_engine.native_credentials c ON c.native_identity_id = b.subject_id::uuid "
        "WHERE b.id = %s",
        (binding,),
    ).fetchone()
    assert row is not None
    identity_id, credential_id = row
    return _World(org, principal, identity_id, _session(conn, identity_id, credential_id))


def _session(conn: PgConnection, identity_id: UUID, credential_id: UUID) -> UUID:
    session_id = uuid4()
    conn.execute(
        "INSERT INTO request_engine.native_sessions (id, native_identity_id, "
        "password_credential_id, token_digest, token_fingerprint, session_epoch, expires_at) "
        "SELECT %s, i.id, %s, %s, %s, i.session_epoch, clock_timestamp() + interval '1 hour' "
        "FROM request_engine.native_identities i WHERE i.id = %s",
        (session_id, credential_id, secrets.token_bytes(32), "0" * 16, identity_id),
    )
    return session_id


def _issue(conn: PgConnection, world: _World, *, ttl: str = "100 seconds") -> _Proof:
    credential_row = uuid4()
    conn.execute(
        "INSERT INTO request_engine.webauthn_credentials (id, native_identity_id, credential_id,"
        " public_key, aaguid) VALUES (%s, %s, %s, %s, %s)",
        (credential_row, world.identity_id, secrets.token_bytes(32), b"k", "0" * 32),
    )
    proof = _Proof(uuid4(), secrets.token_bytes(32), secrets.token_bytes(32))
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
            world.organization_id,
            world.principal_id,
            _KIND,
            proof.action_digest,
            secrets.token_bytes(32),
            credential_row,
            proof.secret_digest,
            ttl,
        ),
    )
    return proof


def _bind(
    conn: PgConnection, world: _World, *, session: UUID | None = None, principal: UUID | None = None
) -> None:
    conn.execute(
        "SELECT set_config('request_engine.organization_id', %s, true),"
        " set_config('request_engine.authenticated_principal_id', %s, true),"
        " set_config('request_engine.authentication_method', 'native_session', true),"
        " set_config('request_engine.credential_id', %s, true)",
        (
            str(world.organization_id),
            str(principal or world.principal_id),
            str(session or world.session_id),
        ),
    )


def _consume(conn: PgConnection, proof: _Proof, *, digest: bytes | None = None) -> tuple[UUID, str]:
    row = conn.execute(
        "SELECT * FROM request_cmd.consume_webauthn_action_proof(%s,%s,%s,%s,'db-proof')",
        (proof.proof_id, proof.secret_digest, _KIND, digest or proof.action_digest),
    ).fetchone()
    assert row is not None
    return row[0], row[1]


def _status(admin: PgConnection, proof: _Proof) -> str:
    row = admin.execute(
        "SELECT status FROM request_engine.webauthn_action_proofs WHERE id = %s", (proof.proof_id,)
    ).fetchone()
    assert row is not None
    return str(row[0])


def _sqlstate(conn: PgConnection, world: _World, proof: _Proof, **binding: Any) -> str | None:
    digest = binding.pop("digest", None)
    try:
        with conn.transaction():
            _bind(conn, world, **binding)
            _consume(conn, proof, digest=digest)
    except psycopg.Error as exc:
        return exc.sqlstate
    return None


@pytest.fixture
def app_conn(app_role_conn_factory: Callable[[], PgConnection]) -> Iterator[PgConnection]:
    yield app_role_conn_factory()


def test_proof_is_consumed_once_and_records_secret_free_evidence(
    admin_conn: PgConnection, app_conn: PgConnection
) -> None:
    world = _world(admin_conn)
    proof = _issue(admin_conn, world)
    with app_conn.transaction():
        _bind(app_conn, world)
        proof_id, credential_hash = _consume(app_conn, proof)
    assert proof_id == proof.proof_id
    stored = admin_conn.execute(
        "SELECT encode(sha256(c.credential_id), 'hex') FROM request_engine.webauthn_credentials c"
        " JOIN request_engine.webauthn_action_proofs p ON p.credential_row_id = c.id"
        " WHERE p.id = %s",
        (proof.proof_id,),
    ).fetchone()
    assert stored == (credential_hash,)
    assert _status(admin_conn, proof) == "consumed"
    assert _sqlstate(app_conn, world, proof) == "RAP01"


def test_mismatch_and_foreign_context_fail_closed_without_burning_the_proof(
    admin_conn: PgConnection, app_conn: PgConnection
) -> None:
    world = _world(admin_conn)
    other = _world(admin_conn)
    proof = _issue(admin_conn, world)
    other_session = _session(
        admin_conn,
        world.identity_id,
        admin_conn.execute(
            "SELECT id FROM request_engine.native_credentials WHERE native_identity_id = %s",
            (world.identity_id,),
        ).fetchone()[0],  # type: ignore[index]
    )

    assert _sqlstate(app_conn, world, proof, digest=hashlib.sha256(b"other").digest()) == "RAP02"
    assert _sqlstate(app_conn, world, proof, session=other_session) == "RAP01"
    assert _sqlstate(app_conn, world, proof, principal=other.principal_id) == "RAP01"
    # The same proof presented inside another tenant's transaction is opaque.
    assert _sqlstate(app_conn, other, proof, session=world.session_id) == "RAP01"
    assert _status(admin_conn, proof) == "issued"
    assert _sqlstate(app_conn, world, proof) is None


def test_expired_proof_is_rejected(admin_conn: PgConnection, app_conn: PgConnection) -> None:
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
    assert _sqlstate(app_conn, world, proof) == "RAP01"
    assert _status(admin_conn, proof) == "issued"


def test_runtime_role_has_no_direct_access_to_proofs(
    admin_conn: PgConnection, app_conn: PgConnection
) -> None:
    world = _world(admin_conn)
    _issue(admin_conn, world)
    with pytest.raises(psycopg.errors.InsufficientPrivilege), app_conn.transaction():
        _bind(app_conn, world)
        app_conn.execute("SELECT count(*) FROM request_engine.webauthn_action_proofs")


def test_two_concurrent_consumptions_have_exactly_one_winner(
    admin_conn: PgConnection, app_role_conn_factory: Callable[[], PgConnection]
) -> None:
    world = _world(admin_conn)
    proof = _issue(admin_conn, world)
    first, second = app_role_conn_factory(), app_role_conn_factory()
    pid_row = second.execute("SELECT pg_backend_pid()").fetchone()
    assert pid_row is not None
    second_pid = int(pid_row[0])
    outcome: dict[str, str | None] = {}

    with first.transaction():
        _bind(first, world)
        _consume(first, proof)

        def contender() -> None:
            outcome["second"] = _sqlstate(second, world, proof)

        thread = threading.Thread(target=contender)
        thread.start()
        # Deterministic: wait until the contender is blocked on the proof row lock.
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
