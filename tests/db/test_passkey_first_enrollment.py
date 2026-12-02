"""PostgreSQL backstops of passkey-first enrollment and the recovery cool-down (ADR 0026).

Protected guarantees: INV-PASSKEY-FIRST-ENROLLMENT-001, INV-RECOVERY-COOLDOWN-001 and the
passkey-only reading of INV-CONTROLLER-CONTINUITY-001. Plausible defects caught: the
runtime login can write the ceremony table or call the internal writer directly (minting
credentials and sessions without a proof); a ceremony opens for a proof that does not
exist or for longer than ten minutes; an identity without any credential, or with only a
revoked passkey, counts as credentialed; the cool-down applies to offline recovery codes,
ends early, or stays open on a missing/absurd setting. Direct SQL builds only
prerequisites (authority, identity, credential rows) and calls the functions under test.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import Connection

pytestmark = [pytest.mark.postgres, pytest.mark.security, pytest.mark.invariant]
PgConnection = Connection[Any]

_FINALIZE = (
    "request_auth.finalize_native_passkey_enrollment(uuid, bytea, bytea, text, bytea, uuid, "
    "uuid, bytea, bytea, bigint, text, boolean, boolean, boolean, text, text, uuid, bytea, "
    "text, timestamp with time zone)"
)
_BEGIN = (
    "SELECT request_auth.begin_native_passkey_enrollment("
    "%(id)s, %(purpose)s, %(binding)s, %(reference)s, %(identity)s, %(login)s, "
    "%(user_handle)s, %(handle)s, %(challenge)s, %(expires_at)s)"
)


def _identity(conn: PgConnection) -> tuple[UUID, UUID]:
    authority_id, identity_id = uuid4(), uuid4()
    conn.execute(
        "INSERT INTO request_engine.identity_authorities(id,kind,issuer_or_environment) "
        "VALUES(%s,'native',%s)",
        (authority_id, f"native-passkey-first-db-{authority_id}"),
    )
    conn.execute(
        "INSERT INTO request_engine.native_identities(id,identity_authority_id,login_handle) "
        "VALUES(%s,%s,%s)",
        (identity_id, authority_id, f"+1809{uuid4().int % 10_000_000:07d}"),
    )
    return authority_id, identity_id


def _passkey(conn: PgConnection, identity_id: UUID) -> UUID:
    row_id = uuid4()
    conn.execute(
        "INSERT INTO request_engine.webauthn_credentials "
        "(id, native_identity_id, credential_id, public_key, aaguid, user_handle, rp_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, 'localhost')",
        (row_id, identity_id, uuid4().bytes + uuid4().bytes, b"\x01" * 77, "0" * 32, b"h" * 32),
    )
    return row_id


def _ceremony(**overrides: Any) -> dict[str, Any]:
    return {
        "id": uuid4(),
        "purpose": "account_invitation",
        "binding": uuid4().bytes + uuid4().bytes,
        "reference": None,
        "identity": uuid4(),
        "login": "+18095550101",
        "user_handle": b"u" * 32,
        "handle": uuid4().bytes + uuid4().bytes,
        "challenge": uuid4().bytes + uuid4().bytes,
        "expires_at": datetime.now(UTC) + timedelta(minutes=5),
        **overrides,
    }


def test_the_runtime_login_reaches_ceremonies_only_through_proof_bound_functions(
    admin_conn: PgConnection, app_role_conn_factory: Callable[[], PgConnection]
) -> None:
    assert admin_conn.execute(
        "SELECT has_table_privilege('request_engine_app', "
        "       'request_engine.native_passkey_enrollments', "
        "       'SELECT, INSERT, UPDATE, DELETE'), "
        "       has_function_privilege('request_engine_app', %s, 'EXECUTE'), "
        "       has_function_privilege('public', %s, 'EXECUTE')",
        (_FINALIZE, _FINALIZE),
    ).fetchone() == (False, False, False)
    with app_role_conn_factory() as app:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app.execute("SELECT count(*) FROM request_engine.native_passkey_enrollments")
        app.rollback()
        # No proof, no ceremony: an unknown code, a staff proof and a recovery proof that
        # do not exist open nothing, and neither does a lifetime beyond ten minutes.
        refusals = [
            _ceremony(),
            _ceremony(purpose="staff_invitation", reference=uuid4()),
            _ceremony(purpose="recovery", reference=uuid4(), login=None),
            _ceremony(expires_at=datetime.now(UTC) + timedelta(minutes=11)),
            _ceremony(purpose="account_invitation", reference=uuid4()),
            _ceremony(login=" +18095550101"),
        ]
        for parameters in refusals:
            assert app.execute(_BEGIN, parameters).fetchone() == (False,)
        app.commit()
    assert admin_conn.execute(
        "SELECT count(*) FROM request_engine.native_passkey_enrollments"
    ).fetchone() == (0,)


def test_a_passkey_alone_makes_a_native_identity_credentialed(admin_conn: PgConnection) -> None:
    authority_id, identity_id = _identity(admin_conn)
    locked = "SELECT request_auth.lock_credentialed_native_identity(%s, %s)"
    # An identity nobody can sign in to is never credentialed.
    assert admin_conn.execute(locked, (authority_id, identity_id)).fetchone() == (False,)
    passkey_id = _passkey(admin_conn, identity_id)
    assert admin_conn.execute(locked, (authority_id, identity_id)).fetchone() == (True,)
    assert admin_conn.execute(locked, (uuid4(), identity_id)).fetchone() == (False,)
    admin_conn.execute(
        "UPDATE request_engine.webauthn_credentials "
        "SET status = 'revoked', revoked_at = clock_timestamp() WHERE id = %s",
        (passkey_id,),
    )
    assert admin_conn.execute(locked, (authority_id, identity_id)).fetchone() == (False,)
    assert admin_conn.execute(
        "SELECT has_password, active_passkeys, verified_recovery_addresses "
        "FROM request_auth.read_native_sign_in_methods(%s)",
        (identity_id,),
    ).fetchone() == (False, 0, 0)


@pytest.mark.parametrize(
    ("method", "age", "cooldown_seconds", "active"),
    [
        ("email_passkey", timedelta(hours=23, minutes=59), 86400, True),
        ("email_passkey", timedelta(hours=24, minutes=1), 86400, False),
        ("delivered_recovery_proof", timedelta(minutes=1), 86400, True),
        ("delivered_recovery_proof", timedelta(minutes=1), 0, False),
        # A code the person kept offline is not delayed.
        ("offline_recovery_code", timedelta(minutes=1), 86400, False),
        # A missing or absurd setting fails closed for every method.
        ("offline_recovery_code", timedelta(days=400), None, True),
        ("email_passkey", timedelta(days=400), -1, True),
        ("email_passkey", timedelta(days=400), 2592001, True),
    ],
)
def test_cooldown_holds_only_delivered_recoveries_and_fails_closed(
    admin_conn: PgConnection,
    method: str,
    age: timedelta,
    cooldown_seconds: int | None,
    active: bool,
) -> None:
    assert admin_conn.execute(
        "SELECT request_engine.native_recovery_cooldown_active("
        "%s, clock_timestamp() - %s::interval, %s)",
        (method, age, cooldown_seconds),
    ).fetchone() == (active,)
