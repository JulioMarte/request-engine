"""INV-SIGN-IN-CODE-001/-SESSION-001/-PASSKEY-COOLDOWN-001 over real HTTP (ADR 0027).

A person on a new device asks for a code, the worker sends it to their WhatsApp through the
webhook transport, they type it and get a session. Plausible defects caught: the answer
reveals whether the account exists; the code is stored (or logged in the delivery row) in
clear; it is reusable, outlives five minutes, or survives more than five wrong attempts; an
older code keeps working after a new request; the per-account limits do not hold; the
delivery is not marked as a platform delivery; the code session counts as a recent proof
for staff authority or passkey management; a passkey added from a code session approves
actions or steps up before its waiting period, or signs in to a "fresh" session; no
«new access» notice is queued. Direct SQL only creates the authority/organization, moves
clocks (time passing) and reads state; the channels service is the only double.
"""

import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fido2.utils import websafe_decode
from httpx import ASGITransport, AsyncClient
from psycopg import Connection
from software_webauthn_authenticator import SoftwareAuthenticator

from request_engine.bootstrap.native_auth_whatsapp_delivery_worker import (
    build_native_auth_whatsapp_delivery_worker,
)
from request_engine.entrypoints.http.app import create_native_app
from request_engine.modules.communications.contracts.delivery import (
    ProviderDeliveryResult,
    ProviderDeliveryStatus,
    ProviderLookupRequest,
    ProviderSendRequest,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_sign_in_code import SignInCodeKey
from request_engine.platform.security.webauthn import WebAuthnPolicy

from .native_provisioning_support import provision_tenant_root, tenant_headers

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.security, pytest.mark.adversarial]
PgConnection = Connection[Any]
ORIGIN = "http://localhost:5173"
KEY = b"sign-in-code-e2e-key-that-is-long-enough-32b"
PASSWORD = "a password nobody will remember"
START = "/auth/native/sign-in-code:start"
SIGN_IN = "/auth/native/sessions:sign-in-code"
_POLICY = WebAuthnPolicy(
    rp_id="localhost",
    rp_name="Request Engine",
    allowed_origins=frozenset({"https://localhost"}),
    origin_rp_ids=((ORIGIN, "localhost"),),
)


class RecordingChannels:
    """The channels webhook boundary: records what the engine hands off."""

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


def _independent_digest(handle: str, code: str) -> bytes:
    message = f"request-engine.native-sign-in-code.v1\n{handle}\n{code}".encode()
    return hmac.new(KEY, message, hashlib.sha256).digest()


def _handle() -> str:
    return f"1809{uuid4().int % 10_000_000:07d}"


def _authority(conn: PgConnection) -> UUID:
    authority_id = uuid4()
    conn.execute(
        "INSERT INTO request_engine.identity_authorities(id,kind,issuer_or_environment) "
        "VALUES(%s,'native',%s)",
        (authority_id, f"native-sign-in-code-{authority_id}"),
    )
    return authority_id


def _app(sessions: SessionFactory, authority_id: UUID) -> Any:
    return create_native_app(
        session_factory=sessions,
        native_identity_authority_id=authority_id,
        appointment_option_signing_key=b"sign-in-code-e2e-signing-key-v1-32b",
        webauthn_policy=_POLICY,
        webauthn_decoy_key=b"k" * 32,
        native_sign_in_code_key=KEY,
    )


async def _enroll(api: AsyncClient, handle: str) -> UUID:
    enrolled = await api.post(
        "/auth/native/identities", json={"login_handle": handle, "password": PASSWORD}
    )
    assert enrolled.status_code == 201, enrolled.text
    return UUID(enrolled.json()["native_identity_id"])


async def _deliver(worker_sessions: SessionFactory) -> RecordingChannels:
    channels = RecordingChannels()
    worker = build_native_auth_whatsapp_delivery_worker(
        worker_sessions, {"webhook": channels}, SignInCodeKey(KEY)
    )
    assert worker is not None
    await worker.run_once()
    return channels


async def _code(api: AsyncClient, worker_sessions: SessionFactory, handle: str) -> str:
    answer = await api.post(START, json={"login_handle": handle})
    assert answer.status_code == 202
    channels = await _deliver(worker_sessions)
    assert len(channels.sent) == 1, channels.sent
    return str(channels.sent[0].render_context["code"])


def _let_time_pass(conn: PgConnection, identity_id: UUID, seconds: int) -> None:
    conn.execute(
        "UPDATE request_engine.native_sign_in_code_challenges"
        " SET created_at = created_at - make_interval(secs => %s),"
        " expires_at = expires_at - make_interval(secs => %s)"
        " WHERE native_identity_id = %s",
        (seconds, seconds, identity_id),
    )


def _wrong(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


async def _add_passkey(api: AsyncClient, token: str, device: SoftwareAuthenticator) -> Any:
    headers = {"Authorization": f"Bearer {token}", "X-RE-WebAuthn-Origin": ORIGIN}
    options = await api.post(
        "/auth/native/sessions/current/webauthn/registration-options", headers=headers
    )
    assert options.status_code == 200, options.text
    public_key = options.json()["public_key"]
    return await api.post(
        "/auth/native/sessions/current/webauthn/registrations",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "credential": device.registration_credential(
                challenge=websafe_decode(public_key["challenge"]), public_key=public_key
            ),
            "friendly_name": "Teléfono nuevo",
        },
    )


@pytest.mark.asyncio
async def test_a_whatsapp_code_signs_in_once_within_five_minutes_and_five_attempts(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
    e2e_worker_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    app = _app(e2e_session_factory, _authority(conn))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://api.test") as api:
        handle = _handle()
        identity_id = await _enroll(api, handle)
        email_identity = await _enroll(api, f"ana-{uuid4().hex[:8]}@correo.example")

        # Neutral answers: unknown, non-phone, real and limited requests look the same.
        answers = [
            await api.post(START, json={"login_handle": handle}),
            await api.post(START, json={"login_handle": _handle()}),
            await api.post(START, json={"login_handle": "ana@correo.example"}),
            await api.post(START, json={"login_handle": handle}),  # inside the 30 seconds
        ]
        assert {answer.status_code for answer in answers} == {202}
        assert {answer.content for answer in answers} == {b""}
        assert {answer.headers["cache-control"] for answer in answers} == {"no-store"}
        assert (await api.post(START, json={})).status_code == 422
        extra = await api.post(START, json={"login_handle": handle, "channel": "sms"})
        assert extra.status_code == 422
        rows = conn.execute(
            "SELECT c.native_identity_id, c.status, c.code_digest IS NULL, d.status,"
            " d.destination, d.render_values ? 'code'"
            " FROM request_engine.native_sign_in_code_challenges c"
            " JOIN request_engine.native_auth_whatsapp_deliveries d ON d.challenge_id = c.id"
            " WHERE c.native_identity_id IN (%s, %s)",
            (identity_id, email_identity),
        ).fetchall()
        assert rows == [(identity_id, "open", True, "pending", f"+{handle}", False)]

        # The worker mints the code, stores only its HMAC and hands a PLATFORM delivery
        # to channels.
        channels = await _deliver(e2e_worker_session_factory)
        assert len(channels.sent) == 1
        sent = channels.sent[0]
        code = str(sent.render_context["code"])
        assert len(code) == 6 and code.isdigit()
        assert (sent.channel, sent.destination, sent.template_key) == (
            "whatsapp",
            f"+{handle}",
            "auth.sign_in_code",
        )
        assert (sent.scope, sent.organization_id, sent.contact_point_id) == (
            "platform",
            None,
            None,
        )
        assert sent.render_context["expires_minutes"] == 5
        assert sent.render_context["purpose"] == "auth.sign_in_code"
        assert sent.expires_at is not None
        assert sent.expires_at <= datetime.now(UTC) + timedelta(minutes=5)
        stored = conn.execute(
            "SELECT c.code_digest, c.expires_at - c.created_at, d.status, d.render_values,"
            " d.provider_message_id"
            " FROM request_engine.native_sign_in_code_challenges c"
            " JOIN request_engine.native_auth_whatsapp_deliveries d ON d.challenge_id = c.id"
            " WHERE c.native_identity_id = %s",
            (identity_id,),
        ).fetchone()
        assert stored is not None
        assert bytes(stored[0]) == _independent_digest(handle, code)
        assert stored[1] == timedelta(minutes=5)
        assert (stored[2], stored[3], stored[4]) == ("accepted", {"expires_minutes": 5}, "wamid.1")
        assert code not in str(
            conn.execute(
                "SELECT json_agg(row_to_json(d))"
                " FROM request_engine.native_auth_whatsapp_deliveries d"
                " WHERE native_identity_id = %s",
                (identity_id,),
            ).fetchone()
        )

        # Wrong code, then the right one: an out-of-band session; the code is single use.
        wrong = await api.post(SIGN_IN, json={"login_handle": handle, "code": _wrong(code)})
        assert wrong.status_code == 401
        unknown = await api.post(SIGN_IN, json={"login_handle": _handle(), "code": code})
        assert unknown.status_code == 401
        assert (await api.post(SIGN_IN, json={"login_handle": handle})).status_code == 422
        signed_in = await api.post(SIGN_IN, json={"login_handle": handle, "code": code})
        assert signed_in.status_code == 201, signed_in.text
        assert signed_in.headers["cache-control"] == "no-store"
        body = signed_in.json()
        assert body["authentication_assurance"] == "out_of_band"
        assert body["user_verified"] is False
        assert body["authentication_methods"] == ["sign_in_code"]
        assert body["native_identity_id"] == str(identity_id)
        current = await api.get(
            "/auth/native/sessions/current",
            headers={"Authorization": f"Bearer {body['access_token']}"},
        )
        assert current.status_code == 200, current.text
        assert current.json()["authentication_assurance"] == "out_of_band"
        assert current.json()["freshness_eligible"] is False
        again = await api.post(SIGN_IN, json={"login_handle": handle, "code": code})
        assert again.status_code == 401
        assert conn.execute(
            "SELECT status, failed_attempts FROM request_engine.native_sign_in_code_challenges"
            " WHERE native_identity_id = %s",
            (identity_id,),
        ).fetchall() == [("consumed", 1)]

        # A new request replaces the previous code.
        _let_time_pass(conn, identity_id, 31)
        first = await _code(api, e2e_worker_session_factory, handle)
        _let_time_pass(conn, identity_id, 31)
        second = await _code(api, e2e_worker_session_factory, handle)
        if first != second:
            replaced = await api.post(SIGN_IN, json={"login_handle": handle, "code": first})
            assert replaced.status_code == 401
        statuses = [
            row[0]
            for row in conn.execute(
                "SELECT status FROM request_engine.native_sign_in_code_challenges"
                " WHERE native_identity_id = %s ORDER BY created_at",
                (identity_id,),
            ).fetchall()
        ]
        assert statuses == ["consumed", "superseded", "open"]

        # Five minutes later the open code is dead even if typed correctly.
        _let_time_pass(conn, identity_id, 301)
        late = await api.post(SIGN_IN, json={"login_handle": handle, "code": second})
        assert late.status_code == 401

        # Five wrong attempts end the code: the right one no longer works.
        _let_time_pass(conn, identity_id, 31)
        fifth = await _code(api, e2e_worker_session_factory, handle)
        for _ in range(5):
            miss = await api.post(SIGN_IN, json={"login_handle": handle, "code": _wrong(fifth)})
            assert miss.status_code == 401
        exhausted = await api.post(SIGN_IN, json={"login_handle": handle, "code": fifth})
        assert exhausted.status_code == 401
        assert conn.execute(
            "SELECT status, failed_attempts FROM request_engine.native_sign_in_code_challenges"
            " WHERE native_identity_id = %s ORDER BY created_at DESC LIMIT 1",
            (identity_id,),
        ).fetchone() == ("exhausted", 5)
        assert [
            row[0]
            for row in conn.execute(
                "SELECT status FROM request_engine.native_sign_in_code_challenges"
                " WHERE native_identity_id = %s ORDER BY created_at",
                (identity_id,),
            ).fetchall()
        ] == ["consumed", "superseded", "expired", "exhausted"]

        # Six requests per hour at most: the seventh inside the hour creates nothing.
        _let_time_pass(conn, identity_id, 31)
        for _ in range(2):
            await api.post(START, json={"login_handle": handle})
            _let_time_pass(conn, identity_id, 31)
        in_hour = conn.execute(
            "SELECT count(*) FROM request_engine.native_sign_in_code_challenges"
            " WHERE native_identity_id = %s AND created_at > clock_timestamp() - interval '1 hour'",
            (identity_id,),
        ).fetchone()
        assert in_hour == (6,)
        await api.post(START, json={"login_handle": handle})
        after = conn.execute(
            "SELECT count(*) FROM request_engine.native_sign_in_code_challenges"
            " WHERE native_identity_id = %s",
            (identity_id,),
        ).fetchone()
        assert after == (6,)


@pytest.mark.asyncio
async def test_a_code_session_never_changes_authority_and_its_new_passkey_waits(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
    e2e_worker_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    authority_id = _authority(conn)
    app = _app(e2e_session_factory, authority_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://api.test") as api:
        handle = _handle()
        identity_id = await _enroll(api, handle)
        organization_id, _controller = provision_tenant_root(
            conn, identity_authority_id=authority_id, native_identity_id=identity_id
        )
        login = await api.post(
            "/auth/native/sessions", json={"login_handle": handle, "password": PASSWORD}
        )
        password_token = login.json()["access_token"]
        old_phone = SoftwareAuthenticator(rp_id="localhost", origin=ORIGIN)
        assert (await _add_passkey(api, password_token, old_phone)).status_code == 201

        def invite(token: str) -> Any:
            return api.post(
                "/v1/staff/invitations",
                headers=tenant_headers(
                    token=token, organization_id=organization_id, idempotency_key=uuid4().hex
                ),
                json={"delivery": "link", "provenance_reference": "codigo whatsapp"},
            )

        # Control: a fresh password session may invite (proves the request is valid).
        control = await invite(password_token)
        assert control.status_code == 201, control.text

        code = await _code(api, e2e_worker_session_factory, handle)
        signed_in = await api.post(SIGN_IN, json={"login_handle": handle, "code": code})
        assert signed_in.status_code == 201, signed_in.text
        code_token = signed_in.json()["access_token"]
        code_bearer = {"Authorization": f"Bearer {code_token}"}

        # Ordinary reads work; anything that wants a recent proof is refused.
        assert (
            await api.get("/auth/native/sessions/current", headers=code_bearer)
        ).status_code == 200
        refused = await invite(code_token)
        assert refused.status_code == 403, refused.text
        assert refused.json()["error"]["code"] == "reauthentication_required"
        listed = await api.get(
            "/auth/native/sessions/current/webauthn/credentials", headers=code_bearer
        )
        assert listed.status_code == 200, listed.text
        old_id = listed.json()["credentials"][0]["credential_id"]
        removal = await api.delete(
            f"/auth/native/sessions/current/webauthn/credentials/{old_id}", headers=code_bearer
        )
        assert removal.status_code == 403
        assert removal.json()["error"]["code"] == "reauthentication_required"
        # PostgreSQL backstop: the same removal straight at the definer is refused too.
        session_id = UUID(code_token.split(".")[0])
        assert conn.execute(
            "SELECT request_auth.revoke_own_webauthn_credential(%s, %s)", (session_id, old_id)
        ).fetchone() == ("reauthentication_required",)

        # A passkey registered from the code session waits 24 h before approving anything.
        new_phone = SoftwareAuthenticator(rp_id="localhost", origin=ORIGIN)
        added = await _add_passkey(api, code_token, new_phone)
        assert added.status_code == 201, added.text
        waits_until = datetime.fromisoformat(added.json()["action_proofs_from"])
        assert (
            timedelta(hours=23, minutes=59) < waits_until - datetime.now(UTC) <= timedelta(hours=24)
        )
        credentials = {
            row["credential_id"]: row["action_proofs_from"]
            for row in (
                await api.get(
                    "/auth/native/sessions/current/webauthn/credentials", headers=code_bearer
                )
            ).json()["credentials"]
        }
        new_id = added.json()["credential_id"]
        assert credentials[old_id] is None and credentials[new_id] is not None

        # «New access added» goes to the same WhatsApp number, without secrets.
        notice = conn.execute(
            "SELECT destination, render_values ? 'code', render_values->>'passkey_name'"
            " FROM request_engine.native_auth_whatsapp_deliveries"
            " WHERE purpose = 'auth.passkey_added' AND native_identity_id = %s",
            (identity_id,),
        ).fetchall()
        assert notice == [(f"+{handle}", False, "Teléfono nuevo")]
        channels = await _deliver(e2e_worker_session_factory)
        assert [(r.template_key, r.scope, r.destination) for r in channels.sent] == [
            ("auth.passkey_added", "platform", f"+{handle}")
        ]
        assert "code" not in channels.sent[0].render_context

        async def action_proof(token: str, device: SoftwareAuthenticator) -> Any:
            headers = tenant_headers(token=token, organization_id=organization_id)
            options = await api.post(
                "/auth/native/sessions/current/webauthn/action-options",
                headers=headers,
                json={
                    "organization_id": str(organization_id),
                    "action": {
                        "kind": "staff.invite",
                        "delivery": "link",
                        "provenance_reference": "codigo whatsapp",
                    },
                },
            )
            assert options.status_code == 200, options.text
            challenge = websafe_decode(options.json()["public_key"]["challenge"])
            return await api.post(
                "/auth/native/sessions/current/webauthn/action-proofs",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "credential": device.authentication_credential(
                        challenge=challenge, user_verified=True
                    )
                },
            )

        async def step_up(token: str, device: SoftwareAuthenticator) -> Any:
            headers = {"Authorization": f"Bearer {token}", "X-RE-WebAuthn-Origin": ORIGIN}
            options = await api.post(
                "/auth/native/sessions/current/webauthn/step-up-options", headers=headers
            )
            challenge = websafe_decode(options.json()["public_key"]["challenge"])
            return await api.post(
                "/auth/native/sessions/current/webauthn/step-up",
                headers=headers,
                json={
                    "credential": device.authentication_credential(
                        challenge=challenge, user_verified=True
                    )
                },
            )

        assert (await action_proof(code_token, new_phone)).status_code == 401
        assert (await step_up(code_token, new_phone)).status_code == 401
        assert (await invite(code_token)).status_code == 403

        # Signing in with the waiting passkey works, but that session is not "recent".
        options = await api.post(
            "/auth/native/webauthn/authentication-options",
            headers={"X-RE-WebAuthn-Origin": ORIGIN},
            json={},
        )
        new_login = await api.post(
            "/auth/native/webauthn/sessions",
            json={
                "credential": new_phone.authentication_credential(
                    challenge=websafe_decode(options.json()["public_key"]["challenge"])
                )
            },
        )
        assert new_login.status_code == 201, new_login.text
        new_token = new_login.json()["access_token"]
        new_current = await api.get(
            "/auth/native/sessions/current", headers={"Authorization": f"Bearer {new_token}"}
        )
        assert new_current.json()["authentication_assurance"] == "phishing_resistant"
        assert new_current.json()["freshness_eligible"] is False
        late_invite = await invite(new_token)
        assert late_invite.status_code == 403
        assert late_invite.json()["error"]["code"] == "reauthentication_required"

        # The person's old passkey still confirms on the code session (their own device).
        stepped = await step_up(code_token, old_phone)
        assert stepped.status_code == 200, stepped.text
        assert stepped.json()["authentication_assurance"] == "phishing_resistant"
        assert (await invite(code_token)).status_code == 201

        # After the waiting period the new passkey approves like any other.
        conn.execute(
            "UPDATE request_engine.webauthn_credentials"
            " SET action_proofs_from = created_at WHERE id = %s",
            (UUID(new_id),),
        )
        approved = await action_proof(new_token, new_phone)
        assert approved.status_code == 201, approved.text
        with_proof = await api.post(
            "/v1/staff/invitations",
            headers={
                **tenant_headers(
                    token=new_token, organization_id=organization_id, idempotency_key=uuid4().hex
                ),
                "X-RE-Action-Proof": approved.json()["action_proof"],
            },
            json={"delivery": "link", "provenance_reference": "codigo whatsapp"},
        )
        assert with_proof.status_code == 201, with_proof.text
