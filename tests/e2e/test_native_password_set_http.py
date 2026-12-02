"""INV-NATIVE-PASSWORD-SET-001 over real HTTP and PostgreSQL 18 (ADR 0028).

An employee who joined with only a passkey (ADR 0026) decides to also have a password. The
password stays optional and can only be created from a recent passkey confirmation.
Plausible defects caught: a WhatsApp-code session, a password session, a passkey older than
five minutes, a passkey still in its waiting period or an account inside an unfinished
recovery can plant a password (over HTTP or straight at the PostgreSQL definer); an existing
password is silently replaced (rotation without the current password); a weak password is
accepted or half-written; two simultaneous requests leave two passwords; the password is not
usable afterwards or readiness still says has_password false; other sessions are signed out;
no fact or «new access» WhatsApp notice is written; the password text leaks into facts,
deliveries or logs. Direct SQL only creates the authority, marks a recovery posture, calls
the definer directly (backstop), races two definer calls and reads state; time passing is the
API clock moved forward; the channels webhook is the only double.
"""

import logging
import os
import threading
import time
from datetime import datetime, timedelta, tzinfo
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from fido2.utils import websafe_decode
from httpx import ASGITransport, AsyncClient
from psycopg import Connection
from software_webauthn_authenticator import SoftwareAuthenticator

from request_engine.bootstrap.native_auth_whatsapp_delivery_worker import (
    build_native_auth_whatsapp_delivery_worker,
)
from request_engine.entrypoints.http import native_password_set as password_set_routes
from request_engine.entrypoints.http.app import create_native_app
from request_engine.modules.communications.contracts.delivery import (
    ProviderDeliveryResult,
    ProviderDeliveryStatus,
    ProviderLookupRequest,
    ProviderSendRequest,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_auth import hash_password
from request_engine.platform.security.native_sign_in_code import SignInCodeKey
from request_engine.platform.security.webauthn import WebAuthnPolicy

from .native_provisioning_support import provision_tenant_root, tenant_headers

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.security, pytest.mark.adversarial]
PgConnection = Connection[Any]
ORIGIN = "http://localhost:5173"
KEY = b"password-set-e2e-sign-in-code-key-long-enough"
OWNER_PASSWORD = "owner password nobody will remember"
NEW_PASSWORD = "mi clave larga de respaldo 2026"
SET = "/auth/native/password:set"
READINESS = "/auth/native/sessions/current/recovery-readiness"
_POLICY = WebAuthnPolicy(
    rp_id="localhost",
    rp_name="Request Engine",
    allowed_origins=frozenset({"https://localhost"}),
    origin_rp_ids=((ORIGIN, "localhost"),),
)


class RecordingChannels:
    def __init__(self) -> None:
        self.sent: list[ProviderSendRequest] = []

    async def send(self, request: ProviderSendRequest) -> ProviderDeliveryResult:
        self.sent.append(request)
        return ProviderDeliveryResult(
            status=ProviderDeliveryStatus.ACCEPTED,
            provider_message_id=f"wamid.{len(self.sent)}",
            result_data={"http_status": 200, "remote_status": "accepted"},
        )

    async def lookup(self, request: ProviderLookupRequest) -> ProviderDeliveryResult:
        raise AssertionError("platform deliveries are not reconciled")


def _handle() -> str:
    return f"1829{uuid4().int % 10_000_000:07d}"


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _session_id(token: str) -> UUID:
    return UUID(token.split(".")[0])


def _code(response: Any) -> str:
    return str(response.json()["error"]["code"])


def _authority(conn: PgConnection) -> UUID:
    authority_id = uuid4()
    conn.execute(
        "INSERT INTO request_engine.identity_authorities(id,kind,issuer_or_environment) "
        "VALUES(%s,'native',%s)",
        (authority_id, f"native-password-set-{authority_id}"),
    )
    return authority_id


def _app(sessions: SessionFactory, authority_id: UUID) -> Any:
    return create_native_app(
        session_factory=sessions,
        native_identity_authority_id=authority_id,
        appointment_option_signing_key=b"password-set-e2e-signing-key-v1-32b",
        webauthn_policy=_POLICY,
        webauthn_decoy_key=b"k" * 32,
        native_sign_in_code_key=KEY,
    )


async def _deliver(worker_sessions: SessionFactory) -> RecordingChannels:
    channels = RecordingChannels()
    worker = build_native_auth_whatsapp_delivery_worker(
        worker_sessions, {"webhook": channels}, SignInCodeKey(KEY)
    )
    assert worker is not None
    await worker.run_once()
    return channels


async def _owner(api: AsyncClient, conn: PgConnection, authority_id: UUID) -> tuple[UUID, str]:
    handle = _handle()
    enrolled = await api.post(
        "/auth/native/identities", json={"login_handle": handle, "password": OWNER_PASSWORD}
    )
    assert enrolled.status_code == 201, enrolled.text
    organization_id, _ = provision_tenant_root(
        conn,
        identity_authority_id=authority_id,
        native_identity_id=UUID(enrolled.json()["native_identity_id"]),
    )
    login = await api.post(
        "/auth/native/sessions", json={"login_handle": handle, "password": OWNER_PASSWORD}
    )
    assert login.status_code == 201, login.text
    return organization_id, str(login.json()["access_token"])


async def _passkey_only_employee(
    api: AsyncClient, organization_id: UUID, owner_token: str
) -> tuple[str, UUID, str, SoftwareAuthenticator]:
    """An employee who joins by invitation with a passkey and never chooses a password."""

    handle = _handle()
    invited = await api.post(
        "/v1/staff/invitations",
        headers=tenant_headers(
            token=owner_token, organization_id=organization_id, idempotency_key=uuid4().hex
        ),
        json={
            "delivery": "link",
            "recipient_phone_e164": f"+{handle}",
            "provenance_reference": "owner:whatsapp",
        },
    )
    assert invited.status_code in {200, 201}, invited.text
    token = invited.json()["acceptance_token"]
    options = await api.post(
        "/v1/staff/invitations:passkey-options",
        headers={"X-RE-WebAuthn-Origin": ORIGIN},
        json={"invitation_token": token, "login_handle": handle},
    )
    assert options.status_code == 200, options.text
    device = SoftwareAuthenticator(rp_id="localhost", origin=ORIGIN)
    public_key = options.json()["public_key"]
    enrolled = await api.post(
        "/v1/staff/invitations:enroll-passkey",
        json={
            "invitation_token": token,
            "enrollment_handle": options.json()["enrollment_handle"],
            "credential": device.registration_credential(
                challenge=websafe_decode(public_key["challenge"]), public_key=public_key
            ),
            "friendly_name": "Teléfono",
        },
    )
    assert enrolled.status_code == 201, enrolled.text
    body = enrolled.json()
    return handle, UUID(body["native_identity_id"]), body["session"]["access_token"], device


async def _passkey_session(api: AsyncClient, device: SoftwareAuthenticator) -> str:
    options = await api.post(
        "/auth/native/webauthn/authentication-options",
        headers={"X-RE-WebAuthn-Origin": ORIGIN},
        json={},
    )
    login = await api.post(
        "/auth/native/webauthn/sessions",
        json={
            "credential": device.authentication_credential(
                challenge=websafe_decode(options.json()["public_key"]["challenge"])
            )
        },
    )
    assert login.status_code == 201, login.text
    return str(login.json()["access_token"])


class _SixMinutesLater(datetime):
    """The API clock six minutes from now (time passing, without touching stored rows)."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> "_SixMinutesLater":
        moved = datetime.now(tz) + timedelta(minutes=6)
        return cls.fromtimestamp(moved.timestamp(), tz)


def _definer(conn: PgConnection, session_id: UUID) -> str:
    row = conn.execute(
        "SELECT request_auth.set_native_password_from_session(%s, %s, %s)",
        (session_id, uuid4(), hash_password(NEW_PASSWORD)),
    ).fetchone()
    assert row is not None
    return str(row[0])


def _password_rows(conn: PgConnection, identity_id: UUID) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT id, status FROM request_engine.native_credentials"
        " WHERE native_identity_id = %s ORDER BY created_at",
        (identity_id,),
    ).fetchall()


def _independent_connection() -> PgConnection:
    return psycopg.connect(
        host=os.environ.get("PGHOST", "127.0.0.1"),
        port=os.environ.get("PGPORT", "5432"),
        dbname=os.environ.get("PGDATABASE", "request_engine_v3"),
        user=os.environ.get("PGUSER", "request_engine"),
        password=os.environ.get("PGPASSWORD", "request_engine"),
    )


@pytest.mark.asyncio
async def test_a_recent_passkey_session_adds_a_usable_password_once(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
    e2e_worker_session_factory: SessionFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    conn = e2e_admin_conn
    authority_id = _authority(conn)
    app = _app(e2e_session_factory, authority_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://api.test") as api:
        organization_id, owner_token = await _owner(api, conn, authority_id)
        handle, identity_id, token, _ = await _passkey_only_employee(
            api, organization_id, owner_token
        )
        before = await api.get(READINESS, headers=_bearer(token))
        assert before.status_code == 200, before.text
        assert before.json()["has_password"] is False
        assert _password_rows(conn, identity_id) == []

        # Input errors write nothing.
        assert (await api.post(SET, json={"new_password": NEW_PASSWORD})).status_code == 401
        weak = await api.post(SET, headers=_bearer(token), json={"new_password": "corta"})
        assert weak.status_code == 422 and _code(weak) == "password_policy_violation"
        extra = await api.post(
            SET,
            headers=_bearer(token),
            json={"new_password": NEW_PASSWORD, "login_handle": handle},
        )
        assert extra.status_code == 422 and _code(extra) == "validation_failed"
        assert _password_rows(conn, identity_id) == []

        created = await api.post(SET, headers=_bearer(token), json={"new_password": NEW_PASSWORD})
        assert created.status_code == 201, created.text
        assert created.headers["cache-control"] == "no-store"
        credential_id = UUID(created.json()["credential_id"])
        assert _password_rows(conn, identity_id) == [(credential_id, "active")]

        # The same (still signed-in) session now reports the password, and it signs in.
        after = await api.get(READINESS, headers=_bearer(token))
        assert after.status_code == 200 and after.json()["has_password"] is True
        signed_in = await api.post(
            "/auth/native/sessions", json={"login_handle": handle, "password": NEW_PASSWORD}
        )
        assert signed_in.status_code == 201, signed_in.text
        password_token = str(signed_in.json()["access_token"])

        # Never a second password and never a replacement from here.
        again = await api.post(
            SET, headers=_bearer(token), json={"new_password": "otra clave larga distinta 99"}
        )
        assert again.status_code == 409 and _code(again) == "password_already_set"
        assert again.headers["cache-control"] == "no-store"
        # A password session is not a passkey proof (refused before the 409).
        by_password = await api.post(
            SET, headers=_bearer(password_token), json={"new_password": NEW_PASSWORD}
        )
        assert by_password.status_code == 403
        assert _code(by_password) == "phishing_resistant_auth_required"
        assert _password_rows(conn, identity_id) == [(credential_id, "active")]
        old_works = await api.post(
            "/auth/native/sessions", json={"login_handle": handle, "password": NEW_PASSWORD}
        )
        assert old_works.status_code == 201

        # Fact with the session that added it; «new access» notice to the same WhatsApp.
        facts = conn.execute(
            "SELECT native_credential_id, event_kind, session_id"
            " FROM request_engine.native_credential_facts WHERE native_identity_id = %s",
            (identity_id,),
        ).fetchall()
        assert facts == [(credential_id, "password_added", _session_id(token))]
        notices = conn.execute(
            "SELECT destination, native_credential_id, status,"
            " ARRAY(SELECT jsonb_object_keys(render_values) ORDER BY 1)"
            " FROM request_engine.native_auth_whatsapp_deliveries"
            " WHERE purpose = 'auth.password_added' AND native_identity_id = %s",
            (identity_id,),
        ).fetchall()
        assert notices == [(f"+{handle}", credential_id, "pending", ["added_at"])]
        channels = await _deliver(e2e_worker_session_factory)
        sent = [r for r in channels.sent if r.template_key == "auth.password_added"]
        assert [(r.scope, r.destination, r.organization_id, r.contact_point_id) for r in sent] == [
            ("platform", f"+{handle}", None, None)
        ]
        assert set(sent[0].render_context) == {"added_at", "purpose", "scope"}
        assert sent[0].render_context["purpose"] == "auth.password_added"

        # Adding a credential signs nobody out.
        current = await api.get("/auth/native/sessions/current", headers=_bearer(token))
        assert current.status_code == 200

        # The password text is nowhere: facts, deliveries, credential row, logs.
        stored = conn.execute(
            "SELECT (SELECT json_agg(row_to_json(f)) FROM request_engine.native_credential_facts f"
            "         WHERE native_identity_id = %s)::text,"
            "       (SELECT json_agg(row_to_json(d))"
            "          FROM request_engine.native_auth_whatsapp_deliveries d"
            "         WHERE native_identity_id = %s)::text,"
            "       (SELECT verifier FROM request_engine.native_credentials WHERE id = %s)",
            (identity_id, identity_id, credential_id),
        ).fetchone()
        assert stored is not None
        assert all(NEW_PASSWORD not in str(value) for value in stored)
        assert str(stored[2]).startswith("$argon2id$")
        assert NEW_PASSWORD not in caplog.text
        assert NEW_PASSWORD not in str(sent[0].render_context)


@pytest.mark.asyncio
async def test_code_password_stale_waiting_and_restricted_sessions_cannot_add_a_password(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
    e2e_worker_session_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = e2e_admin_conn
    authority_id = _authority(conn)
    app = _app(e2e_session_factory, authority_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://api.test") as api:
        organization_id, owner_token = await _owner(api, conn, authority_id)
        handle, identity_id, enrollment_token, phone = await _passkey_only_employee(
            api, organization_id, owner_token
        )

        # Someone with the WhatsApp number: a code session.
        assert (
            await api.post("/auth/native/sign-in-code:start", json={"login_handle": handle})
        ).status_code == 202
        code = str((await _deliver(e2e_worker_session_factory)).sent[0].render_context["code"])
        code_login = await api.post(
            "/auth/native/sessions:sign-in-code", json={"login_handle": handle, "code": code}
        )
        assert code_login.status_code == 201, code_login.text
        code_token = str(code_login.json()["access_token"])
        by_code = await api.post(
            SET, headers=_bearer(code_token), json={"new_password": NEW_PASSWORD}
        )
        assert by_code.status_code == 403
        assert _code(by_code) == "phishing_resistant_auth_required"
        assert _definer(conn, _session_id(code_token)) == "not_recent_passkey"

        # A passkey the thief adds from the code session waits; signing in with it does not
        # count as a recent passkey.
        headers = {**_bearer(code_token), "X-RE-WebAuthn-Origin": ORIGIN}
        options = await api.post(
            "/auth/native/sessions/current/webauthn/registration-options", headers=headers
        )
        public_key = options.json()["public_key"]
        thief_device = SoftwareAuthenticator(rp_id="localhost", origin=ORIGIN)
        added = await api.post(
            "/auth/native/sessions/current/webauthn/registrations",
            headers=_bearer(code_token),
            json={
                "credential": thief_device.registration_credential(
                    challenge=websafe_decode(public_key["challenge"]), public_key=public_key
                ),
                "friendly_name": "Otro teléfono",
            },
        )
        assert added.status_code == 201, added.text
        assert added.json()["action_proofs_from"] is not None
        waiting_token = await _passkey_session(api, thief_device)
        waiting = await api.post(
            SET, headers=_bearer(waiting_token), json={"new_password": NEW_PASSWORD}
        )
        assert waiting.status_code == 403
        assert _code(waiting) == "recent_authentication_required"
        assert _definer(conn, _session_id(waiting_token)) == "not_recent_passkey"

        # The person's own passkey, six minutes later: no longer recent.
        with monkeypatch.context() as later:
            later.setattr(password_set_routes, "datetime", _SixMinutesLater)
            stale = await api.post(
                SET, headers=_bearer(enrollment_token), json={"new_password": NEW_PASSWORD}
            )
        assert stale.status_code == 403
        assert _code(stale) == "recent_authentication_required"

        # Inside an unfinished account recovery even a fresh passkey cannot add one.
        fresh_token = await _passkey_session(api, phone)
        conn.execute(
            "INSERT INTO request_engine.native_identity_recovery_state"
            " (native_identity_id, state, recovery_epoch, last_recovered_at,"
            "  last_recovery_method) VALUES (%s, 'recovery_restricted', 1, clock_timestamp(),"
            " 'email_passkey')",
            (identity_id,),
        )
        restricted = await api.post(
            SET, headers=_bearer(fresh_token), json={"new_password": NEW_PASSWORD}
        )
        assert restricted.status_code == 403
        assert _code(restricted) == "recovery_completion_required"
        assert _definer(conn, _session_id(fresh_token)) == "recovery_restricted"

        assert _password_rows(conn, identity_id) == []
        assert conn.execute(
            "SELECT count(*) FROM request_engine.native_credential_facts"
            " WHERE native_identity_id = %s",
            (identity_id,),
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT count(*) FROM request_engine.native_auth_whatsapp_deliveries"
            " WHERE purpose = 'auth.password_added' AND native_identity_id = %s",
            (identity_id,),
        ).fetchone() == (0,)

        # Recovery finished; the code session confirmed with the person's own passkey is a
        # genuine recent passkey proof and may add the password.
        conn.execute(
            "UPDATE request_engine.native_identity_recovery_state"
            " SET state = 'normal', completed_at = clock_timestamp(), revision = revision + 1"
            " WHERE native_identity_id = %s",
            (identity_id,),
        )
        step_options = await api.post(
            "/auth/native/sessions/current/webauthn/step-up-options", headers=headers
        )
        stepped = await api.post(
            "/auth/native/sessions/current/webauthn/step-up",
            headers=headers,
            json={
                "credential": phone.authentication_credential(
                    challenge=websafe_decode(step_options.json()["public_key"]["challenge"]),
                    user_verified=True,
                )
            },
        )
        assert stepped.status_code == 200, stepped.text
        allowed = await api.post(
            SET, headers=_bearer(code_token), json={"new_password": NEW_PASSWORD}
        )
        assert allowed.status_code == 201, allowed.text
        assert len(_password_rows(conn, identity_id)) == 1


@pytest.mark.asyncio
@pytest.mark.concurrency
async def test_two_simultaneous_requests_leave_exactly_one_password(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    authority_id = _authority(conn)
    app = _app(e2e_session_factory, authority_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://api.test") as api:
        organization_id, owner_token = await _owner(api, conn, authority_id)
        _, identity_id, token, _ = await _passkey_only_employee(api, organization_id, owner_token)
    results = _race_two_definer_calls(conn, _session_id(token))
    assert results == ["password_already_set"]
    rows = _password_rows(conn, identity_id)
    assert [status for _, status in rows] == ["active"]
    assert conn.execute(
        "SELECT count(*) FROM request_engine.native_credential_facts WHERE native_identity_id = %s",
        (identity_id,),
    ).fetchone() == (1,)


def _race_two_definer_calls(conn: PgConnection, session_id: UUID) -> list[str]:
    """First call holds the identity row uncommitted; the second must wait, then lose."""

    first_verifier = hash_password(NEW_PASSWORD)
    second_verifier = hash_password("la segunda clave larga 2026")
    results: list[str] = []
    with _independent_connection() as first, _independent_connection() as second:
        first_pid = first.info.backend_pid
        first_row = first.execute(
            "SELECT request_auth.set_native_password_from_session(%s, %s, %s)",
            (session_id, uuid4(), first_verifier),
        ).fetchone()
        assert first_row == ("set",)  # still uncommitted: holds the identity row

        def race() -> None:
            row = second.execute(
                "SELECT request_auth.set_native_password_from_session(%s, %s, %s)",
                (session_id, uuid4(), second_verifier),
            ).fetchone()
            second.commit()
            assert row is not None
            results.append(str(row[0]))

        loser = threading.Thread(target=race)
        loser.start()
        deadline = time.monotonic() + 10
        while True:
            blocked = conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                (first_pid,),
            ).fetchone()
            if blocked == (1,):
                break
            assert time.monotonic() < deadline, "the second call never waited on the first"
            time.sleep(0.05)
        first.commit()
        loser.join(timeout=10)
    return results
