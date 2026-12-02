"""INV-WEBAUTHN-SELF-SERVICE-001 over the real HTTP app (ADR 0025).

One person adds a phone passkey (name from the User-Agent) and a computer passkey on the
test-tunnel origin (name chosen), lists, renames and removes them with the bearer session
as the only selector. Plausible defects caught: a second device refused; the RP or the
name not recorded; another person's passkey reachable; a stale session renaming or
removing; removing a passkey leaving its sessions alive or ending the caller's own
unrelated session; the last passkey of a password-less account removable; the routes
missing from OpenAPI or cacheable. Direct SQL only creates the authority, ages a session
(time passing), retires the password (a passkey-only account) and reads state.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from fido2.utils import websafe_decode
from httpx import ASGITransport, AsyncClient
from psycopg import Connection
from software_webauthn_authenticator import SoftwareAuthenticator

from request_engine.entrypoints.http.app import create_native_app
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_auth import issue_opaque_token, parse_opaque_token
from request_engine.platform.security.webauthn import WebAuthnPolicy

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.security, pytest.mark.adversarial]
PgConnection = Connection[Any]
LOCAL = "http://localhost:5173"
TUNNEL = "https://citas-test.quisqueyatech.com"
TUNNEL_RP = "citas-test.quisqueyatech.com"
_POLICY = WebAuthnPolicy(
    rp_id="localhost",
    rp_name="Request Engine",
    allowed_origins=frozenset({"https://localhost"}),
    origin_rp_ids=((LOCAL, "localhost"), (TUNNEL, TUNNEL_RP)),
)
ANDROID_CHROME = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Mobile Safari/537.36"
)
_LIST = "/auth/native/sessions/current/webauthn/credentials"
PASSWORD = "self service passkeys password"


def _error(response: Any) -> str:
    return str(response.json()["error"]["code"])


async def _enroll_and_login(client: AsyncClient, handle: str) -> str:
    enrolled = await client.post(
        "/auth/native/identities", json={"login_handle": handle, "password": PASSWORD}
    )
    assert enrolled.status_code == 201, enrolled.text
    login = await client.post(
        "/auth/native/sessions", json={"login_handle": handle, "password": PASSWORD}
    )
    assert login.status_code == 201, login.text
    return str(login.json()["access_token"])


async def _add_device(
    client: AsyncClient,
    token: str,
    device: SoftwareAuthenticator,
    *,
    friendly_name: str | None = None,
    user_agent: str | None = None,
) -> Any:
    headers = {"Authorization": f"Bearer {token}", "X-RE-WebAuthn-Origin": device.origin}
    options = await client.post(
        "/auth/native/sessions/current/webauthn/registration-options", headers=headers
    )
    assert options.status_code == 200, options.text
    public_key = options.json()["public_key"]
    assert public_key["rp"]["id"] == device.rp_id
    # Any device may register: no attachment restriction, UV "required" (any method).
    assert "authenticatorAttachment" not in public_key["authenticatorSelection"]
    assert public_key["authenticatorSelection"]["userVerification"] == "required"
    body: dict[str, Any] = {
        "credential": device.registration_credential(
            challenge=websafe_decode(public_key["challenge"]), public_key=public_key
        )
    }
    if friendly_name is not None:
        body["friendly_name"] = friendly_name
    register_headers = {"Authorization": f"Bearer {token}"}
    if user_agent is not None:
        register_headers["User-Agent"] = user_agent
    return await client.post(
        "/auth/native/sessions/current/webauthn/registrations",
        headers=register_headers,
        json=body,
    )


async def _passkey_login(client: AsyncClient, device: SoftwareAuthenticator) -> str:
    options = await client.post(
        "/auth/native/webauthn/authentication-options",
        headers={"X-RE-WebAuthn-Origin": device.origin},
        json={},
    )
    challenge = websafe_decode(options.json()["public_key"]["challenge"])
    session = await client.post(
        "/auth/native/webauthn/sessions",
        json={"credential": device.authentication_credential(challenge=challenge)},
    )
    assert session.status_code == 201, session.text
    return str(session.json()["access_token"])


def _stale_copy(conn: PgConnection, token: str) -> str:
    stale = issue_opaque_token()
    conn.execute(
        "INSERT INTO request_engine.native_sessions (id, native_identity_id,"
        " password_credential_id, token_digest, token_fingerprint, session_epoch, created_at,"
        " expires_at) SELECT %s, s.native_identity_id, s.password_credential_id, %s, %s,"
        " s.session_epoch, clock_timestamp() - interval '10 minutes',"
        " clock_timestamp() + interval '1 hour' FROM request_engine.native_sessions s"
        " WHERE s.id = %s",
        (stale.token_id, stale.digest, stale.fingerprint, parse_opaque_token(token).token_id),
    )
    return stale.raw_token


def _credential_status(conn: PgConnection, row_id: str) -> str:
    row = conn.execute(
        "SELECT status FROM request_engine.webauthn_credentials WHERE id = %s", (row_id,)
    ).fetchone()
    assert row is not None
    return str(row[0])


@pytest.mark.asyncio
async def test_a_person_keeps_several_passkeys_and_manages_only_their_own(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    conn = e2e_admin_conn
    authority_id = uuid4()
    conn.execute(
        "INSERT INTO request_engine.identity_authorities(id,kind,issuer_or_environment) "
        "VALUES(%s,'native',%s)",
        (authority_id, f"native-passkeys-{authority_id}"),
    )
    app = create_native_app(
        session_factory=e2e_session_factory,
        native_identity_authority_id=authority_id,
        appointment_option_signing_key=b"passkey-self-service-signing-key-32bytes",
        webauthn_policy=_POLICY,
        webauthn_decoy_key=b"k" * 32,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://api.test") as api:
        token = await _enroll_and_login(api, "ana@example.test")
        stranger = await _enroll_and_login(api, "pedro@example.test")
        bearer = {"Authorization": f"Bearer {token}"}
        phone = SoftwareAuthenticator(rp_id="localhost", origin=LOCAL)
        laptop = SoftwareAuthenticator(rp_id=TUNNEL_RP, origin=TUNNEL)
        strangers_key = SoftwareAuthenticator(rp_id="localhost", origin=LOCAL)

        refused = await _add_device(api, token, phone, friendly_name="bad\x01name")
        assert refused.status_code == 422 and _error(refused) == "passkey_name_invalid"
        added = await _add_device(api, token, phone, user_agent=ANDROID_CHROME)
        assert added.status_code == 201, added.text
        phone_id = added.json()["credential_id"]
        added = await _add_device(api, token, laptop, friendly_name="  Computadora   oficina ")
        assert added.status_code == 201, added.text
        laptop_id = added.json()["credential_id"]
        added = await _add_device(api, stranger, strangers_key)
        assert added.status_code == 201, added.text
        strangers_id = added.json()["credential_id"]

        listed = await api.get(_LIST, headers=bearer)
        assert listed.status_code == 200 and listed.headers["cache-control"] == "no-store"
        rows = listed.json()["credentials"]
        assert [(r["credential_id"], r["name"], r["rp_id"]) for r in rows] == [
            (phone_id, "Android · Chrome", "localhost"),
            (laptop_id, "Computadora oficina", TUNNEL_RP),
        ]
        assert all(r["revocable"] and not r["current_session"] for r in rows)
        assert all(r["created_at"] and r["last_used_at"] is None for r in rows)

        # Each device signs in on its own domain.
        phone_token = await _passkey_login(api, phone)
        laptop_token = await _passkey_login(api, laptop)
        mine = (await api.get(_LIST, headers={"Authorization": f"Bearer {phone_token}"})).json()
        assert [r["current_session"] for r in mine["credentials"]] == [True, False]
        assert mine["credentials"][0]["last_used_at"] is not None

        renamed = await api.patch(
            f"{_LIST}/{phone_id}", headers=bearer, json={"name": "Teléfono de Ana"}
        )
        assert renamed.status_code == 204, renamed.text
        # Another person's passkey: not found, untouched.
        for response in (
            await api.patch(f"{_LIST}/{strangers_id}", headers=bearer, json={"name": "mío"}),
            await api.delete(f"{_LIST}/{strangers_id}", headers=bearer),
        ):
            assert response.status_code == 404 and _error(response) == "passkey_not_found"
        assert _credential_status(conn, strangers_id) == "active"

        # A stale session changes nothing.
        stale = {"Authorization": f"Bearer {_stale_copy(conn, token)}"}
        for response in (
            await api.patch(f"{_LIST}/{phone_id}", headers=stale, json={"name": "x"}),
            await api.delete(f"{_LIST}/{phone_id}", headers=stale),
        ):
            assert response.status_code == 403
            assert _error(response) == "reauthentication_required"
        assert _credential_status(conn, phone_id) == "active"

        # Lost phone, removed from the password session: the phone's session ends, the
        # caller's does not.
        removed = await api.delete(f"{_LIST}/{phone_id}", headers=bearer)
        assert removed.status_code == 200, removed.text
        assert removed.json() == {"current_session_revoked": False}
        assert _credential_status(conn, phone_id) == "revoked"
        gone = await api.get(_LIST, headers={"Authorization": f"Bearer {phone_token}"})
        assert gone.status_code == 401
        names = [r["name"] for r in (await api.get(_LIST, headers=bearer)).json()["credentials"]]
        assert names == ["Computadora oficina"]

        # Passkey-only account: the last passkey stays.
        conn.execute(
            "UPDATE request_engine.native_credentials SET status = 'revoked',"
            " revoked_at = clock_timestamp(), revision = revision + 1"
            " WHERE native_identity_id = (SELECT native_identity_id FROM"
            " request_engine.webauthn_credentials WHERE id = %s) AND status = 'active'",
            (laptop_id,),
        )
        laptop_bearer = {"Authorization": f"Bearer {laptop_token}"}
        [only] = (await api.get(_LIST, headers=laptop_bearer)).json()["credentials"]
        assert only["revocable"] is False
        last = await api.delete(f"{_LIST}/{laptop_id}", headers=laptop_bearer)
        assert last.status_code == 409 and _error(last) == "passkey_last_credential"
        assert _credential_status(conn, laptop_id) == "active"

        facts = conn.execute(
            "SELECT event_kind FROM request_engine.webauthn_credential_facts"
            " WHERE webauthn_credential_id = %s ORDER BY created_at, id",
            (UUID(phone_id),),
        ).fetchall()
        assert [row[0] for row in facts] == ["registered", "renamed", "revoked"]

        operations = {
            operation["operationId"]
            for path in app.openapi()["paths"].values()
            for operation in path.values()
        }
        assert {
            "nativeWebAuthnCurrentCredentialList",
            "nativeWebAuthnCurrentCredentialRename",
            "nativeWebAuthnCurrentCredentialRevoke",
        } <= operations
