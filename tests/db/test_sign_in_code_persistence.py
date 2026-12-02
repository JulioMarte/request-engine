"""PostgreSQL backstops of WhatsApp sign-in codes (ADR 0027, migration 0050).

Protected guarantees: INV-SIGN-IN-CODE-001, INV-SIGN-IN-CODE-SESSION-001 and
INV-SIGN-IN-CODE-PASSKEY-COOLDOWN-001. Plausible defects caught: the runtime login reads or
writes the challenge/delivery tables or calls the worker functions (or the worker calls the
redeem path); a code is accepted after a newer request, by a stale worker fence, or after a
retry withdrew it; a delivery row can carry the code; a session claims the code anchor
without the code method, or a code plus another factor is reported as MFA/out-of-band
wrongly; a Platform Owner can start a code; a cooling passkey makes a session "fresh".
Direct SQL builds prerequisites (authority, identity, credentials, platform binding) and
moves clocks; outcomes come from the functions under test.
"""

import hashlib
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import Connection

from request_engine.platform.security.native_auth import issue_opaque_token

pytestmark = [pytest.mark.postgres, pytest.mark.security, pytest.mark.invariant]
PgConnection = Connection[Any]

_START = "SELECT request_auth.start_native_sign_in_code(%s, %s, %s, %s)"
_REDEEM = (
    "SELECT outcome, native_identity_id FROM request_auth.redeem_native_sign_in_code("
    "%s, %s, %s, %s, %s, %s, clock_timestamp() + interval '1 hour')"
)
_WORKER_FUNCTIONS = (
    "request_auth.claim_native_auth_whatsapp_deliveries(integer, integer)",
    "request_auth.activate_native_sign_in_code(uuid, uuid, integer, bytea)",
    "request_auth.complete_native_auth_whatsapp_delivery(uuid, uuid, text, text, text)",
    "request_auth.retry_native_auth_whatsapp_delivery(uuid, uuid, integer, text)",
    "request_auth.renew_native_auth_whatsapp_delivery_lease(uuid, uuid, integer)",
)
_APP_FUNCTIONS = (
    "request_auth.start_native_sign_in_code(uuid, text, uuid, uuid)",
    "request_auth.redeem_native_sign_in_code(uuid, text, bytea, uuid, bytea, text, "
    "timestamp with time zone)",
)


def _identity(conn: PgConnection, handle: str | None = None) -> tuple[UUID, UUID, str]:
    authority_id, identity_id = uuid4(), uuid4()
    login = handle or f"1809{uuid4().int % 10_000_000:07d}"
    conn.execute(
        "INSERT INTO request_engine.identity_authorities(id,kind,issuer_or_environment) "
        "VALUES(%s,'native',%s)",
        (authority_id, f"native-sign-in-code-db-{authority_id}"),
    )
    conn.execute(
        "INSERT INTO request_engine.native_identities(id,identity_authority_id,login_handle) "
        "VALUES(%s,%s,%s)",
        (identity_id, authority_id, login),
    )
    return authority_id, identity_id, login


def _digest(code: str) -> bytes:
    # The database never sees the key; any 32-byte digest stands in for the HMAC here.
    return hashlib.sha256(code.encode()).digest()


def _redeem(conn: PgConnection, authority_id: UUID, handle: str, code: str) -> Any:
    token = issue_opaque_token()
    return conn.execute(
        _REDEEM,
        (authority_id, handle, _digest(code), token.token_id, token.digest, token.fingerprint),
    ).fetchone()


def _claim(conn: PgConnection) -> Any:
    rows = conn.execute(
        "SELECT delivery_id, generation, claim_token, purpose"
        " FROM request_auth.claim_native_auth_whatsapp_deliveries(10, 60)"
    ).fetchall()
    return rows


def test_runtime_roles_reach_codes_only_through_their_own_functions(
    admin_conn: PgConnection, app_role_conn_factory: Callable[[], PgConnection]
) -> None:
    for table in ("native_sign_in_code_challenges", "native_auth_whatsapp_deliveries"):
        for role in ("request_engine_app", "request_engine_worker"):
            assert admin_conn.execute(
                "SELECT has_table_privilege(%s, %s, 'SELECT, INSERT, UPDATE, DELETE')",
                (role, f"request_engine.{table}"),
            ).fetchone() == (False,)
    for function in _WORKER_FUNCTIONS:
        assert admin_conn.execute(
            "SELECT has_function_privilege('request_engine_worker', %s, 'EXECUTE'),"
            " has_function_privilege('request_engine_app', %s, 'EXECUTE'),"
            " has_function_privilege('public', %s, 'EXECUTE')",
            (function, function, function),
        ).fetchone() == (True, False, False)
    for function in _APP_FUNCTIONS:
        assert admin_conn.execute(
            "SELECT has_function_privilege('request_engine_app', %s, 'EXECUTE'),"
            " has_function_privilege('request_engine_worker', %s, 'EXECUTE')",
            (function, function),
        ).fetchone() == (True, False)
    with app_role_conn_factory() as app:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app.execute("SELECT count(*) FROM request_engine.native_sign_in_code_challenges")
        app.rollback()


def test_only_the_newest_code_of_a_live_fence_works_and_never_lands_in_a_row(
    admin_conn: PgConnection,
) -> None:
    conn = admin_conn
    authority_id, identity_id, handle = _identity(conn)
    first_challenge = uuid4()
    assert conn.execute(_START, (authority_id, handle, first_challenge, uuid4())).fetchone() == (
        True,
    )
    [(delivery_id, generation, token, purpose)] = _claim(conn)
    assert purpose == "auth.sign_in_code"

    # The code cannot be written into the delivery row.
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "UPDATE request_engine.native_auth_whatsapp_deliveries"
            ' SET render_values = render_values || \'{"code": "123456"}\'::jsonb WHERE id = %s',
            (delivery_id,),
        )
    # A stale fence (wrong token or generation) stores nothing.
    activate = "SELECT request_auth.activate_native_sign_in_code(%s, %s, %s, %s)"
    assert conn.execute(
        activate, (delivery_id, uuid4(), generation, _digest("111111"))
    ).fetchone() == (None,)
    assert conn.execute(
        activate, (delivery_id, token, generation + 1, _digest("111111"))
    ).fetchone() == (None,)
    activated = conn.execute(activate, (delivery_id, token, generation, _digest("111111")))
    assert activated.fetchone() not in (None, (None,))
    # A retry withdraws the code it may have sent; the next attempt mints another.
    assert conn.execute(
        "SELECT request_auth.retry_native_auth_whatsapp_delivery(%s, %s, 0, 'timeout')",
        (delivery_id, token),
    ).fetchone() == ("pending",)
    assert _redeem(conn, authority_id, handle, "111111") == ("invalid", None)
    [(_, generation2, token2, _)] = _claim(conn)
    assert generation2 == generation + 1
    conn.execute(activate, (delivery_id, token2, generation2, _digest("222222")))

    # A newer request supersedes the challenge: the old code fails, the late fence stores
    # nothing, and the newer challenge is the only open one.
    conn.execute(
        "UPDATE request_engine.native_sign_in_code_challenges SET"
        " created_at = created_at - interval '31 seconds',"
        " expires_at = expires_at - interval '31 seconds' WHERE native_identity_id = %s",
        (identity_id,),
    )
    assert conn.execute(_START, (authority_id, handle, uuid4(), uuid4())).fetchone() == (True,)
    assert conn.execute(
        activate, (delivery_id, token2, generation2, _digest("333333"))
    ).fetchone() == (None,)
    assert _redeem(conn, authority_id, handle, "222222") == ("invalid", None)
    assert conn.execute(
        "SELECT status FROM request_engine.native_sign_in_code_challenges WHERE id = %s",
        (first_challenge,),
    ).fetchone() == ("superseded",)

    [(new_delivery, new_generation, new_token, _)] = _claim(conn)
    conn.execute(activate, (new_delivery, new_token, new_generation, _digest("444444")))
    outcome = _redeem(conn, authority_id, handle, "444444")
    assert outcome == ("session", identity_id)
    session = conn.execute(
        "SELECT authentication_methods, authentication_assurance, user_verified,"
        " sign_in_code_challenge_id IS NOT NULL, password_credential_id,"
        " webauthn_credential_id, request_auth.native_session_freshness_eligible(id)"
        " FROM request_engine.native_sessions WHERE native_identity_id = %s",
        (identity_id,),
    ).fetchone()
    assert session == (["sign_in_code"], "out_of_band", False, True, None, None, False)


def test_the_session_model_admits_codes_only_as_out_of_band_evidence(
    admin_conn: PgConnection,
) -> None:
    derive = "SELECT request_engine.derive_authentication_assurance(%s::text[], %s, false)"
    cases = [
        (["sign_in_code"], False, "out_of_band"),
        (["sign_in_code", "webauthn"], True, "phishing_resistant"),
        (["sign_in_code", "webauthn"], False, "single_factor"),
        (["sign_in_code", "password"], False, "single_factor"),
        (["password", "totp"], False, "mfa"),
        (["password"], False, "single_factor"),
    ]
    for methods, uv, expected in cases:
        assert admin_conn.execute(derive, (methods, uv)).fetchone() == (expected,)

    authority_id, identity_id, _ = _identity(admin_conn)
    del authority_id
    password_id = uuid4()
    admin_conn.execute(
        "INSERT INTO request_engine.native_credentials(id, native_identity_id, verifier)"
        " VALUES (%s, %s, %s)",
        (password_id, identity_id, "$argon2id$" + "x" * 40),
    )
    token = issue_opaque_token()
    # A password session cannot pretend to be a code session (or vice versa).
    with pytest.raises(psycopg.errors.CheckViolation):
        admin_conn.execute(
            "INSERT INTO request_engine.native_sessions (id, native_identity_id,"
            " password_credential_id, token_digest, token_fingerprint, session_epoch,"
            " expires_at, authentication_methods, authentication_assurance)"
            " VALUES (%s, %s, %s, %s, %s, 1, clock_timestamp() + interval '1 hour',"
            " ARRAY['password'], 'out_of_band')",
            (token.token_id, identity_id, password_id, token.digest, token.fingerprint),
        )


def test_platform_owners_and_non_phone_handles_never_get_a_code(admin_conn: PgConnection) -> None:
    authority_id, identity_id, handle = _identity(admin_conn)
    principal_id = uuid4()
    admin_conn.execute(
        "INSERT INTO request_engine.principals(id, principal_plane, principal_kind,"
        " external_subject) VALUES (%s, 'platform', 'human', %s)",
        (principal_id, f"platform-owner-{principal_id}"),
    )
    admin_conn.execute(
        "INSERT INTO request_engine.identity_bindings(principal_id, principal_plane,"
        " identity_authority_id, subject_id, status) VALUES (%s, 'platform', %s, %s, 'active')",
        (principal_id, authority_id, str(identity_id)),
    )
    assert admin_conn.execute(_START, (authority_id, handle, uuid4(), uuid4())).fetchone() == (
        False,
    )
    other_authority, _, _ = _identity(admin_conn, handle=f"ana-{uuid4().hex[:6]}@correo.example")
    assert admin_conn.execute(
        _START, (other_authority, "ana@correo.example", uuid4(), uuid4())
    ).fetchone() == (False,)
    assert admin_conn.execute(
        "SELECT count(*) FROM request_engine.native_sign_in_code_challenges"
        " WHERE native_identity_id = %s",
        (identity_id,),
    ).fetchone() == (0,)


def test_a_cooling_passkey_session_is_not_a_recent_proof_until_reproven(
    admin_conn: PgConnection,
) -> None:
    _, identity_id, _ = _identity(admin_conn)
    passkey_id = uuid4()
    admin_conn.execute(
        "INSERT INTO request_engine.webauthn_credentials (id, native_identity_id, credential_id,"
        " public_key, aaguid, user_handle, rp_id, action_proofs_from)"
        " VALUES (%s, %s, %s, %s, %s, %s, 'localhost', clock_timestamp() + interval '1 day')",
        (passkey_id, identity_id, uuid4().bytes + uuid4().bytes, b"\x01" * 77, "0" * 32, b"h" * 32),
    )
    token = issue_opaque_token()
    admin_conn.execute(
        "INSERT INTO request_engine.native_sessions (id, native_identity_id,"
        " webauthn_credential_id, token_digest, token_fingerprint, session_epoch, expires_at,"
        " authentication_methods, authentication_assurance, user_verified)"
        " VALUES (%s, %s, %s, %s, %s, 1, clock_timestamp() + interval '1 hour',"
        " ARRAY['webauthn'], 'phishing_resistant', true)",
        (token.token_id, identity_id, passkey_id, token.digest, token.fingerprint),
    )
    fresh = "SELECT request_auth.native_session_freshness_eligible(%s)"
    assert admin_conn.execute(fresh, (token.token_id,)).fetchone() == (False,)
    # A later proof (another credential: the cooling one is refused by step-up) counts.
    admin_conn.execute(
        "UPDATE request_engine.native_sessions SET last_authenticated_at = clock_timestamp()"
        " WHERE id = %s",
        (token.token_id,),
    )
    assert admin_conn.execute(fresh, (token.token_id,)).fetchone() == (True,)
    admin_conn.execute(
        "UPDATE request_engine.webauthn_credentials SET action_proofs_from = created_at"
        " WHERE id = %s",
        (passkey_id,),
    )
    assert admin_conn.execute(fresh, (uuid4(),)).fetchone() == (False,)
