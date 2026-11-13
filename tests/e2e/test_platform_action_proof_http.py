"""INV-PLATFORM-ACTION-PROOF-001 / INV-WEBAUTHN-ORIGIN-RP-001 over the real HTTP apps (ADR 0024).

The platform owner claims the installation (passkey at ``https://localhost``), adds a
second passkey from the test tunnel origin and approves "invite this phone as the owner
of a new business" with a platform-scope action proof. Plausible defects caught: the
owner invitation accepted from a stale session; a proof reusable, transferable to another
invitation body, usable after expiry or completed on the tenant route; a mismatch that
still creates the invitation; the phone not stored/returned; WebAuthn options built for a
relying party other than the one allowlisted for the reported origin; an unlisted origin
accepted at begin or in the signed client data; and an assertion whose authenticator RP
hash does not match the signed origin's RP. Direct SQL only ages sessions/proofs (time
passing) and reads authoritative state.
"""

import copy
from typing import Any
from uuid import UUID, uuid4

import pytest
from fido2.utils import websafe_decode
from httpx import ASGITransport, AsyncClient
from psycopg import Connection
from software_webauthn_authenticator import SoftwareAuthenticator

from request_engine.entrypoints.http.app import create_native_app
from request_engine.entrypoints.http.platform_control_app import create_platform_control_app
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_auth import issue_opaque_token, parse_opaque_token
from request_engine.platform.security.webauthn import WebAuthnPolicy

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.security, pytest.mark.adversarial]
PgConnection = Connection[Any]
ROOT_PASSWORD = "root platform proof password"
LOCAL = "https://localhost"
DEV_APP = "http://localhost:5173"
TUNNEL = "https://citas-test.quisqueyatech.com"
TUNNEL_RP = "citas-test.quisqueyatech.com"
_POLICY = WebAuthnPolicy(
    rp_id="localhost",
    rp_name="Request Engine",
    allowed_origins=frozenset({LOCAL}),
    origin_rp_ids=((DEV_APP, "localhost"), (TUNNEL, TUNNEL_RP)),
)
_ENDPOINT = "/v1/platform/account-invitations"
_OPTIONS = "/auth/native/sessions/current/webauthn/platform-action-options"
_PROOFS = "/auth/native/sessions/current/webauthn/platform-action-proofs"


def _error(response: Any) -> str:
    return str(response.json()["error"]["code"])


async def _claim(client: AsyncClient) -> SoftwareAuthenticator:
    issued = await client.post("/v1/setup/sessions")
    assert issued.status_code == 201, issued.text
    setup = {"Authorization": f"Setup {issued.json()['token']}"}
    prepared = await client.post(
        "/v1/setup/native-identity",
        headers=setup,
        json={"login_handle": "root@example.test", "password": ROOT_PASSWORD},
    )
    assert prepared.status_code == 204, prepared.text
    # No reported origin: the default relying party (backward compatible).
    options = (await client.post("/v1/setup/webauthn/registration-options", headers=setup)).json()[
        "public_key"
    ]
    assert options["rp"]["id"] == "localhost"
    authenticator = SoftwareAuthenticator(rp_id="localhost", origin=LOCAL)
    registered = await client.post(
        "/v1/setup/webauthn/registrations",
        headers=setup,
        json={
            "credential": authenticator.registration_credential(
                challenge=websafe_decode(options["challenge"]), public_key=options
            )
        },
    )
    assert registered.status_code == 204, registered.text
    assert (await client.post("/v1/setup/recovery-codes", headers=setup)).status_code == 201
    claimed = await client.post(
        "/v1/setup:finalize",
        headers={**setup, "Idempotency-Key": "platform-proof-claim"},
        json={"claim_provenance": "e2e:platform-action-proof"},
    )
    assert claimed.status_code == 201, claimed.text
    return authenticator


async def _login(client: AsyncClient) -> str:
    login = await client.post(
        "/auth/native/sessions",
        json={"login_handle": "root@example.test", "password": ROOT_PASSWORD},
    )
    assert login.status_code == 201, login.text
    return str(login.json()["access_token"])


def _stale_session(conn: PgConnection, fresh_token: str) -> str:
    """A genuinely stale password session of the same identity (proof 10 minutes old)."""

    token = issue_opaque_token()
    conn.execute(
        "INSERT INTO request_engine.native_sessions (id, native_identity_id,"
        " password_credential_id, token_digest, token_fingerprint, session_epoch, created_at,"
        " expires_at) SELECT %s, s.native_identity_id, s.password_credential_id, %s, %s,"
        " s.session_epoch, clock_timestamp() - interval '10 minutes',"
        " clock_timestamp() + interval '1 hour' FROM request_engine.native_sessions s"
        " WHERE s.id = %s",
        (token.token_id, token.digest, token.fingerprint, parse_opaque_token(fresh_token).token_id),
    )
    return token.raw_token


async def _proof(
    client: AsyncClient,
    token: str,
    authenticator: SoftwareAuthenticator,
    action: dict[str, Any],
    *,
    origin: str | None,
) -> Any:
    headers = {"Authorization": f"Bearer {token}"}
    if origin is not None:
        headers["X-RE-WebAuthn-Origin"] = origin
    options = await client.post(_OPTIONS, headers=headers, json={"action": action})
    assert options.status_code == 200, options.text
    assert options.headers["cache-control"] == "no-store"
    public_key = options.json()["public_key"]
    assert public_key["rpId"] == authenticator.rp_id
    challenge = websafe_decode(public_key["challenge"])
    # The authenticator signs the action digest itself (nonce || digest).
    assert challenge[32:].hex() == options.json()["action_digest"]
    return await client.post(
        _PROOFS,
        headers={"Authorization": f"Bearer {token}"},
        json={"credential": authenticator.authentication_credential(challenge=challenge)},
    )


def _invitation_count(conn: PgConnection) -> int:
    row = conn.execute("SELECT count(*) FROM request_engine.account_invitations").fetchone()
    assert row is not None
    return int(row[0])


@pytest.mark.asyncio
async def test_owner_invitation_needs_freshness_or_a_platform_proof_of_exactly_that_body(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
    platform_read_session_factory: SessionFactory,
    platform_control_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    authority_id = uuid4()
    conn.execute(
        "INSERT INTO request_engine.identity_authorities(id,kind,issuer_or_environment) "
        "VALUES(%s,'native',%s)",
        (authority_id, f"native-platform-proof-{authority_id}"),
    )
    conn.execute(
        "INSERT INTO request_engine.platform_instance "
        "(id,built_in_native_authority_id,built_in_workload_authority_id) VALUES(%s,%s,%s)",
        (uuid4(), authority_id, uuid4()),
    )
    control = create_platform_control_app(
        auth_session_factory=e2e_session_factory,
        platform_read_session_factory=platform_read_session_factory,
        platform_write_session_factory=platform_control_session_factory,
        native_authority_id=authority_id,
        webauthn_policy=_POLICY,
        webauthn_decoy_key=b"p" * 32,
    )
    runtime = create_native_app(
        session_factory=e2e_session_factory,
        native_identity_authority_id=authority_id,
        appointment_option_signing_key=b"platform-action-proof-signing-key-32bytes",
        webauthn_policy=_POLICY,
        webauthn_decoy_key=b"p" * 32,
    )
    async with (
        AsyncClient(transport=ASGITransport(app=control), base_url="https://control.test") as cp,
        AsyncClient(transport=ASGITransport(app=runtime), base_url="https://api.test") as api,
    ):
        local_key = await _claim(cp)
        fresh = await _login(cp)
        bearer = {"Authorization": f"Bearer {fresh}"}

        # Relying party per origin: registration from the tunnel uses the tunnel RP.
        tunnel_options = await cp.post(
            "/auth/native/sessions/current/webauthn/registration-options",
            headers={**bearer, "X-RE-WebAuthn-Origin": TUNNEL},
        )
        assert tunnel_options.status_code == 200, tunnel_options.text
        public_key = tunnel_options.json()["public_key"]
        assert public_key["rp"]["id"] == TUNNEL_RP
        tunnel_key = SoftwareAuthenticator(rp_id=TUNNEL_RP, origin=TUNNEL)
        registered = await cp.post(
            "/auth/native/sessions/current/webauthn/registrations",
            headers=bearer,
            json={
                "credential": tunnel_key.registration_credential(
                    challenge=websafe_decode(public_key["challenge"]), public_key=public_key
                )
            },
        )
        assert registered.status_code == 201, registered.text
        # The browser's own Origin header selects the RP too (login and step-up).
        for path, body in (
            ("/auth/native/webauthn/authentication-options", {"login_handle": None}),
            ("/auth/native/sessions/current/webauthn/step-up-options", None),
        ):
            for origin, rp in ((DEV_APP, "localhost"), (TUNNEL, TUNNEL_RP), (LOCAL, "localhost")):
                started = await cp.post(path, headers={**bearer, "Origin": origin}, json=body)
                assert started.status_code == 200, started.text
                assert started.json()["public_key"]["rpId"] == rp
            # An origin outside the allowlist is refused before any ceremony starts.
            refused = await cp.post(
                path, headers={**bearer, "Origin": "https://evil.example"}, json=body
            )
            assert refused.status_code == 403 and _error(refused) == "webauthn_origin_not_allowed"
        refused = await cp.post(
            "/auth/native/sessions/current/webauthn/registration-options",
            headers={**bearer, "X-RE-WebAuthn-Origin": "https://citas-test.quisqueyatech.com.evil"},
        )
        assert refused.status_code == 403 and _error(refused) == "webauthn_origin_not_allowed"

        body = {
            "delivery": "shared_code",
            "max_organizations": 1,
            "recipient_phone_e164": "+1 809 555 0123",
            "provenance_reference": "whatsapp: invitar dueno",
        }
        action = {
            "kind": "platform.account_invite",
            "delivery": "shared_code",
            "max_organizations": 1,
            "recipient_phone_e164": "+18095550123",
        }

        # A stale session cannot invite a business owner without a proof.
        stale = _stale_session(conn, fresh)
        stale_headers = {"Authorization": f"Bearer {stale}"}
        refused = await cp.post(
            _ENDPOINT, headers={**stale_headers, "Idempotency-Key": "stale"}, json=body
        )
        assert refused.status_code == 403 and _error(refused) == "reauthentication_required"
        assert _invitation_count(conn) == 0

        # Proof signed by the tunnel passkey for exactly this invitation.
        issued = await _proof(cp, stale, tunnel_key, action, origin=TUNNEL)
        assert issued.status_code == 201, issued.text
        assert issued.headers["cache-control"] == "no-store"
        proof = issued.json()["action_proof"]
        assert issued.json()["action_kind"] == "platform.account_invite"
        assert "organization_id" not in issued.json()
        assert conn.execute(
            "SELECT organization_id, status FROM request_engine.webauthn_action_proofs"
            " WHERE id = %s",
            (parse_opaque_token(proof).token_id,),
        ).fetchone() == (None, "issued")

        # Another phone, another limit or another delivery is a different action.
        for changed in (
            {**body, "recipient_phone_e164": "+18095550199"},
            {**body, "max_organizations": 2},
            {**body, "delivery": "email", "email": "dueno@example.test"},
        ):
            mismatch = await cp.post(
                _ENDPOINT,
                headers={
                    **stale_headers,
                    "Idempotency-Key": f"m-{uuid4().hex}",
                    "X-RE-Action-Proof": proof,
                },
                json=changed,
            )
            if changed.get("delivery") == "email":
                # No mailer composed: refused before any proof is consumed.
                assert mismatch.status_code == 503, mismatch.text
            else:
                assert mismatch.status_code == 403, mismatch.text
                assert _error(mismatch) == "action_proof_mismatch"
        assert _invitation_count(conn) == 0

        approved = await cp.post(
            _ENDPOINT,
            headers={**stale_headers, "Idempotency-Key": "approved", "X-RE-Action-Proof": proof},
            json={**body, "provenance_reference": "aprobado con huella"},
        )
        assert approved.status_code == 201, approved.text
        invitation = approved.json()
        assert invitation["recipient_phone_e164"] == "+18095550123"
        assert invitation["invitation_token"] and invitation["token_available"] is True
        assert conn.execute(
            "SELECT status, consumed_command FROM request_engine.webauthn_action_proofs"
            " WHERE id = %s",
            (parse_opaque_token(proof).token_id,),
        ).fetchone() == (
            "consumed",
            f"platform_account_invitation_create:{invitation['invitation_id']}",
        )
        assert conn.execute(
            "SELECT recipient_phone_e164 FROM request_engine.account_invitations WHERE id = %s",
            (UUID(invitation["invitation_id"]),),
        ).fetchone() == ("+18095550123",)
        listed = await cp.get(f"{_ENDPOINT}/{invitation['invitation_id']}", headers=bearer)
        assert listed.status_code == 200, listed.text
        assert listed.json()["recipient_phone_e164"] == "+18095550123"

        # Single use: the same proof cannot create a second invitation.
        reused = await cp.post(
            _ENDPOINT,
            headers={**stale_headers, "Idempotency-Key": "reused", "X-RE-Action-Proof": proof},
            json=body,
        )
        assert reused.status_code == 403 and _error(reused) == "action_proof_invalid"
        assert _invitation_count(conn) == 1

        # An expired proof is refused (time passing simulated on the proof row).
        expiring = (await _proof(cp, stale, local_key, action, origin=LOCAL)).json()["action_proof"]
        conn.execute(
            "UPDATE request_engine.webauthn_action_proofs SET"
            " issued_at = clock_timestamp() - interval '200 seconds',"
            " proof_expires_at = clock_timestamp() - interval '100 seconds' WHERE id = %s",
            (parse_opaque_token(expiring).token_id,),
        )
        expired = await cp.post(
            _ENDPOINT,
            headers={**stale_headers, "Idempotency-Key": "expired", "X-RE-Action-Proof": expiring},
            json=body,
        )
        assert expired.status_code == 403 and _error(expired) == "action_proof_invalid"
        assert _invitation_count(conn) == 1

        # A platform ceremony cannot be completed on the tenant route.
        options = await cp.post(
            _OPTIONS, headers={**stale_headers, "Origin": TUNNEL}, json={"action": action}
        )
        challenge = websafe_decode(options.json()["public_key"]["challenge"])
        on_tenant_route = await api.post(
            "/auth/native/sessions/current/webauthn/action-proofs",
            headers=stale_headers,
            json={"credential": tunnel_key.authentication_credential(challenge=challenge)},
        )
        assert on_tenant_route.status_code == 401, on_tenant_route.text

        # The verifier trusts only the signed origin: unlisted origin, or an RP hash that
        # is not the signed origin's RP, is rejected.
        for forged_origin in ("https://evil.quisqueyatech.com", LOCAL):
            options = await cp.post(
                _OPTIONS,
                headers={**stale_headers, "X-RE-WebAuthn-Origin": TUNNEL},
                json={"action": action},
            )
            forged = copy.copy(tunnel_key)
            forged.origin = forged_origin
            rejected = await cp.post(
                _PROOFS,
                headers=stale_headers,
                json={
                    "credential": forged.authentication_credential(
                        challenge=websafe_decode(options.json()["public_key"]["challenge"])
                    )
                },
            )
            assert rejected.status_code == 401, (forged_origin, rejected.text)
        assert conn.execute(
            "SELECT count(*) FROM request_engine.webauthn_action_proofs"
            " WHERE status IN ('issued','consumed') AND organization_id IS NULL"
        ).fetchone() == (2,)
