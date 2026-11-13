"""INV-WEBAUTHN-SELF-SERVICE-001: several passkeys per person, managed by that person (ADR 0025).

Real PostgreSQL 18 through a release-shaped app LOGIN. Plausible defects caught: a second
device refused (or the same device registered twice); the RP of a registration not
recorded, or allow-lists still offering the other origin's credentials; a session renaming
or revoking another identity's passkey; a stale (> 5 min) or recovery session changing
passkeys; the last passkey of a password-less account removable (sequentially or by two
concurrent revokes); revocation leaving the sessions that signed in with that passkey
alive, or ending the acting session that signed in with a different one; no append-only
fact; app-role access to the facts table. Direct SQL only ages sessions (time passing),
retires the password (a passkey-only account) and reads authoritative state.
"""

import threading
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from fido2.utils import websafe_encode
from native_authority_gate_support import wait_for_lock_wait
from psycopg import Connection
from software_webauthn_authenticator import SoftwareAuthenticator

from request_engine.entrypoints.http.native_runtime import build_native_auth_runtime
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.db.webauthn_store import PostgresWebAuthnStore
from request_engine.platform.security.native_auth import issue_opaque_token, parse_opaque_token
from request_engine.platform.security.native_webauthn_auth import NativeWebAuthnAuthService
from request_engine.platform.security.native_webauthn_credentials import (
    LastPasskeyRequired,
    NativeWebAuthnCredentialService,
    PasskeyNameInvalid,
    PasskeyNotFound,
    PasskeyReauthenticationRequired,
)
from request_engine.platform.security.webauthn import WebAuthnPolicy

PgConnection = Connection[Any]
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.invariant,
    pytest.mark.adversarial,
    pytest.mark.security,
]

LOCAL = "http://localhost:5173"
TUNNEL = "https://citas-test.quisqueyatech.com"
TUNNEL_RP = "citas-test.quisqueyatech.com"
_POLICY = WebAuthnPolicy(
    rp_id="localhost",
    rp_name="Request Engine",
    allowed_origins=frozenset({"https://localhost"}),
    origin_rp_ids=((LOCAL, "localhost"), (TUNNEL, TUNNEL_RP)),
)
PASSWORD = "self service passkey password"


class _World:
    def __init__(self, admin_conn: PgConnection, factory: SessionFactory) -> None:
        self.admin = admin_conn
        self.store = PostgresWebAuthnStore(factory)
        self.auth = NativeWebAuthnAuthService(policy=_POLICY, store=self.store)
        self.manage = NativeWebAuthnCredentialService(store=self.store, default_rp_id="localhost")
        self.factory = factory

    async def identity(self, handle: str) -> UUID:
        authority_id = uuid4()
        self.admin.execute(
            "INSERT INTO request_engine.identity_authorities(id, kind, issuer_or_environment) "
            "VALUES (%s, 'native', %s)",
            (authority_id, f"passkey-self-service-{uuid4().hex}"),
        )
        enrolled = await build_native_auth_runtime(self.factory).service.enroll_password_identity(
            identity_authority_id=authority_id, login_handle=handle, password=PASSWORD
        )
        return enrolled.native_identity_id

    async def register(
        self, identity: UUID, device: SoftwareAuthenticator, name: str | None = None
    ) -> UUID:
        options = await self.auth.begin_registration(
            native_identity_id=identity, origin=device.origin
        )
        return await self.auth.complete_registration(
            credential=device.registration_credential(
                challenge=options.challenge, public_key=options.public_key
            ),
            native_identity_id=identity,
            friendly_name=name,
        )

    async def sign_in(self, identity: UUID, device: SoftwareAuthenticator) -> UUID:
        options = await self.auth.begin_authentication(
            native_identity_id=identity, origin=device.origin
        )
        issued = await self.auth.complete_authentication(
            native_identity_id=identity,
            credential=device.authentication_credential(challenge=options.challenge),
        )
        return parse_opaque_token(issued.raw_token).token_id

    def retire_password(self, identity: UUID) -> None:
        self.admin.execute(
            "UPDATE request_engine.native_credentials SET status = 'revoked',"
            " revoked_at = clock_timestamp(), revision = revision + 1"
            " WHERE native_identity_id = %s AND status = 'active'",
            (identity,),
        )

    def stale_copy(self, session_id: UUID) -> UUID:
        """The same sign-in, ten minutes old (sessions are immutable; time passing)."""

        token = issue_opaque_token()
        self.admin.execute(
            "INSERT INTO request_engine.native_sessions (id, native_identity_id,"
            " password_credential_id, webauthn_credential_id, token_digest, token_fingerprint,"
            " session_epoch, created_at, expires_at, authentication_methods,"
            " authentication_assurance, user_verified)"
            " SELECT %s, s.native_identity_id, s.password_credential_id,"
            " s.webauthn_credential_id, %s, %s, s.session_epoch,"
            " clock_timestamp() - interval '10 minutes', clock_timestamp() + interval '1 hour',"
            " s.authentication_methods, s.authentication_assurance, s.user_verified"
            " FROM request_engine.native_sessions s WHERE s.id = %s",
            (token.token_id, token.digest, token.fingerprint, session_id),
        )
        return token.token_id

    def status(self, table: str, row_id: UUID) -> str:
        query = {
            "credential": "SELECT status FROM request_engine.webauthn_credentials WHERE id = %s",
            "session": "SELECT status FROM request_engine.native_sessions WHERE id = %s",
        }[table]
        row = self.admin.execute(query, (row_id,)).fetchone()  # type: ignore[arg-type]
        assert row is not None
        return str(row[0])

    def facts(self, credential: UUID) -> list[tuple[str, str | None]]:
        rows = self.admin.execute(
            "SELECT event_kind, friendly_name FROM request_engine.webauthn_credential_facts"
            " WHERE webauthn_credential_id = %s ORDER BY created_at, id",
            (credential,),
        ).fetchall()
        return [(str(kind), None if name is None else str(name)) for kind, name in rows]


@pytest.mark.asyncio
async def test_several_devices_register_and_each_signs_in_with_its_own_rp(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _World(admin_conn, command_session_factory)
    identity = await world.identity("several-devices@example.test")
    phone = SoftwareAuthenticator(rp_id="localhost", origin=LOCAL)
    laptop = SoftwareAuthenticator(rp_id="localhost", origin=LOCAL)
    tunnel_phone = SoftwareAuthenticator(rp_id=TUNNEL_RP, origin=TUNNEL)

    phone_id = await world.register(identity, phone, "Android · Chrome")
    # The exclude list names the phone (same RP) so the browser refuses a duplicate, but a
    # second device registers fine.
    options = await world.auth.begin_registration(native_identity_id=identity, origin=LOCAL)
    excluded = {item["id"] for item in options.public_key.get("excludeCredentials", [])}
    assert excluded == {websafe_encode(phone.credential_id)}
    laptop_id = await world.register(identity, laptop)
    tunnel_id = await world.register(identity, tunnel_phone, "Teléfono del túnel")

    rows = admin_conn.execute(
        "SELECT id, rp_id, friendly_name FROM request_engine.webauthn_credentials"
        " WHERE native_identity_id = %s AND status = 'active'",
        (identity,),
    ).fetchall()
    assert {(UUID(str(r[0])), r[1], r[2]) for r in rows} == {
        (phone_id, "localhost", "Android · Chrome"),
        (laptop_id, "localhost", None),
        (tunnel_id, TUNNEL_RP, "Teléfono del túnel"),
    }
    assert world.facts(phone_id) == [("registered", "Android · Chrome")]

    # Every device signs in; the allow-list of an origin carries only its own RP's keys.
    local_options = await world.auth.begin_authentication(native_identity_id=identity, origin=LOCAL)
    allowed = {item["id"] for item in local_options.public_key["allowCredentials"]}
    assert allowed == {websafe_encode(phone.credential_id), websafe_encode(laptop.credential_id)}
    tunnel_options = await world.auth.begin_authentication(
        native_identity_id=identity, origin=TUNNEL
    )
    assert [item["id"] for item in tunnel_options.public_key["allowCredentials"]] == [
        websafe_encode(tunnel_phone.credential_id)
    ]
    for device in (phone, laptop, tunnel_phone):
        assert world.status("session", await world.sign_in(identity, device)) == "active"


@pytest.mark.asyncio
async def test_legacy_credential_without_rp_belongs_to_the_default_rp(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _World(admin_conn, command_session_factory)
    identity = await world.identity("legacy-rp@example.test")
    device = SoftwareAuthenticator(rp_id="localhost", origin=LOCAL)
    row_id = await world.register(identity, device)
    admin_conn.execute(
        "UPDATE request_engine.webauthn_credentials SET rp_id = NULL WHERE id = %s", (row_id,)
    )
    local = await world.auth.begin_authentication(native_identity_id=identity, origin=LOCAL)
    assert [item["id"] for item in local.public_key["allowCredentials"]] == [
        websafe_encode(device.credential_id)
    ]
    tunnel = await world.auth.begin_authentication(native_identity_id=identity, origin=TUNNEL)
    assert "allowCredentials" not in tunnel.public_key or not tunnel.public_key["allowCredentials"]
    session = await world.sign_in(identity, device)
    [listed] = await world.manage.list_own(session_id=session)
    assert listed.rp_id is None and listed.signed_in_with


@pytest.mark.asyncio
async def test_rename_and_revoke_are_own_fresh_and_never_strand_a_passwordless_account(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _World(admin_conn, command_session_factory)
    identity = await world.identity("own-passkeys@example.test")
    stranger = await world.identity("stranger-passkeys@example.test")
    phone = SoftwareAuthenticator(rp_id="localhost", origin=LOCAL)
    laptop = SoftwareAuthenticator(rp_id="localhost", origin=LOCAL)
    other = SoftwareAuthenticator(rp_id="localhost", origin=LOCAL)
    phone_id = await world.register(identity, phone)
    laptop_id = await world.register(identity, laptop)
    other_id = await world.register(stranger, other)
    world.retire_password(identity)
    phone_session = await world.sign_in(identity, phone)
    laptop_session = await world.sign_in(identity, laptop)

    listed = await world.manage.list_own(session_id=laptop_session)
    assert [(row.id, row.signed_in_with, row.revocable) for row in listed] == [
        (phone_id, False, True),
        (laptop_id, True, True),
    ]

    # Another person's passkey is invisible: not found, untouched.
    with pytest.raises(PasskeyNotFound):
        await world.manage.rename(session_id=laptop_session, credential_row_id=other_id, name="x")
    with pytest.raises(PasskeyNotFound):
        await world.manage.revoke(session_id=laptop_session, credential_row_id=other_id)
    assert world.status("credential", other_id) == "active"

    for bad in ("", "   ", "a" * 65, "tab\there"):
        with pytest.raises(PasskeyNameInvalid):
            await world.manage.rename(
                session_id=laptop_session, credential_row_id=phone_id, name=bad
            )
    await world.manage.rename(
        session_id=laptop_session, credential_row_id=phone_id, name="  Teléfono   de Ana "
    )
    assert world.facts(phone_id)[-1] == ("renamed", "Teléfono de Ana")

    # A stale session changes nothing.
    stale = world.stale_copy(laptop_session)
    with pytest.raises(PasskeyReauthenticationRequired):
        await world.manage.rename(session_id=stale, credential_row_id=phone_id, name="z")
    with pytest.raises(PasskeyReauthenticationRequired):
        await world.manage.revoke(session_id=stale, credential_row_id=phone_id)
    assert world.status("credential", phone_id) == "active"
    assert world.facts(phone_id)[-1] == ("renamed", "Teléfono de Ana")

    # From the fresh laptop session: removing the lost phone ends the phone's session and
    # keeps the laptop's.
    outcome = await world.manage.revoke(session_id=laptop_session, credential_row_id=phone_id)
    assert outcome.current_session_revoked is False
    assert world.status("credential", phone_id) == "revoked"
    assert world.status("session", phone_session) == "revoked"
    assert world.status("session", laptop_session) == "active"
    assert world.facts(phone_id)[-1] == ("revoked", None)

    # The laptop is now the only key of a password-less account: refused, still active.
    [only] = await world.manage.list_own(session_id=laptop_session)
    assert only.id == laptop_id and only.revocable is False
    with pytest.raises(LastPasskeyRequired):
        await world.manage.revoke(session_id=laptop_session, credential_row_id=laptop_id)
    assert world.status("credential", laptop_id) == "active"


@pytest.mark.asyncio
async def test_with_a_password_the_last_passkey_can_go_and_its_session_ends(
    admin_conn: PgConnection, command_session_factory: SessionFactory
) -> None:
    world = _World(admin_conn, command_session_factory)
    identity = await world.identity("password-and-key@example.test")
    phone = SoftwareAuthenticator(rp_id="localhost", origin=LOCAL)
    phone_id = await world.register(identity, phone)
    session = await world.sign_in(identity, phone)
    outcome = await world.manage.revoke(session_id=session, credential_row_id=phone_id)
    assert outcome.current_session_revoked is True
    assert world.status("session", session) == "revoked"
    assert world.status("credential", phone_id) == "revoked"


@pytest.mark.asyncio
async def test_two_concurrent_revokes_cannot_remove_both_last_passkeys(
    admin_conn: PgConnection,
    command_session_factory: SessionFactory,
    app_role_conn_factory: Callable[[], PgConnection],
) -> None:
    world = _World(admin_conn, command_session_factory)
    identity = await world.identity("race-passkeys@example.test")
    phone = SoftwareAuthenticator(rp_id="localhost", origin=LOCAL)
    laptop = SoftwareAuthenticator(rp_id="localhost", origin=LOCAL)
    phone_id = await world.register(identity, phone)
    laptop_id = await world.register(identity, laptop)
    world.retire_password(identity)
    # Two tabs of the same phone session remove BOTH keys at the same time. The phone
    # session survives the laptop's removal, so only the identity-row serialization can
    # stop the second removal (a session-row conflict cannot mask a missing guard).
    phone_session = await world.sign_in(identity, phone)

    first = app_role_conn_factory()
    second = app_role_conn_factory()
    first_pid = int(first.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
    second_pid = int(second.execute("SELECT pg_backend_pid()").fetchone()[0])  # type: ignore[index]
    first.commit()
    second.commit()
    winner = first.execute(
        "SELECT request_auth.revoke_own_webauthn_credential(%s, %s)", (phone_session, laptop_id)
    ).fetchone()
    assert winner == ("revoked",)  # uncommitted: holds the identity row

    outcome: dict[str, object] = {}

    def contend() -> None:
        try:
            outcome["row"] = second.execute(
                "SELECT request_auth.revoke_own_webauthn_credential(%s, %s)",
                (phone_session, phone_id),
            ).fetchone()
            second.commit()
        except Exception as exc:  # pragma: no cover - surfaced below
            outcome["error"] = exc

    thread = threading.Thread(target=contend)
    thread.start()
    assert wait_for_lock_wait(admin_conn, second_pid, blocker_pid=first_pid)
    first.commit()
    thread.join(timeout=20)
    assert not thread.is_alive()
    # The loser decides after the winner committed: the phone is now the last key.
    assert outcome.get("row") == ("last_credential",), outcome
    assert world.status("session", phone_session) == "active"
    assert world.status("credential", phone_id) == "active"
    assert world.status("credential", laptop_id) == "revoked"


def test_facts_are_private_and_append_only(
    admin_conn: PgConnection, app_role_conn: PgConnection
) -> None:
    row = app_role_conn.execute(
        "SELECT has_table_privilege(current_user, 'request_engine.webauthn_credential_facts',"
        " 'SELECT, INSERT, UPDATE, DELETE')"
    ).fetchone()
    assert row == (False,)
    for signature in (
        "read_own_webauthn_credentials(uuid)",
        "rename_own_webauthn_credential(uuid, uuid, text)",
        "revoke_own_webauthn_credential(uuid, uuid)",
        "read_webauthn_credentials(uuid)",
        (
            "finalize_webauthn_registration(bytea, uuid, bytea, bytea, bigint, text, "
            "boolean, boolean, boolean, text, text)"
        ),
    ):
        proc = admin_conn.execute(
            "SELECT pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig,"
            " has_function_privilege('request_engine_app', p.oid, 'EXECUTE'),"
            " EXISTS (SELECT 1 FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner)))"
            "         WHERE grantee = 0 AND privilege_type = 'EXECUTE')"
            " FROM pg_proc p WHERE p.oid = to_regprocedure(%s)",
            (f"request_auth.{signature}",),
        ).fetchone()
        assert proc == (
            "request_engine_schema_owner",
            True,
            ["search_path=pg_catalog, request_engine"],
            True,
            False,
        ), signature
    trigger = admin_conn.execute(
        "SELECT count(*) FROM pg_trigger WHERE tgrelid ="
        " 'request_engine.webauthn_credential_facts'::regclass AND NOT tgisinternal"
    ).fetchone()
    assert trigger == (1,)
