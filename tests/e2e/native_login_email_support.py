"""World builders for the login-email journeys (ADR 0029).

Same worlds as test_native_password_set_http.py (passkey-only employee) and
test_self_service_business_http.py (claimed Platform Owner), kept public here so the
login-email proof does not reach into another suite's private helpers.
"""

from __future__ import annotations

import os
from typing import Any
from uuid import UUID, uuid4

import psycopg
from fido2.utils import websafe_decode
from httpx import AsyncClient
from psycopg import Connection
from software_webauthn_authenticator import SoftwareAuthenticator

from request_engine.entrypoints.http.app import create_native_app
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.webauthn import WebAuthnPolicy

from .native_provisioning_support import provision_tenant_root, tenant_headers

PgConnection = Connection[Any]
ORIGIN = "http://localhost:5173"
SIGN_IN_CODE_KEY = b"login-email-e2e-sign-in-code-key-long-enough"
OWNER_PASSWORD = "owner password nobody will remember"
ROOT_PASSWORD = "root platform proof password"
_POLICY = WebAuthnPolicy(
    rp_id="localhost",
    rp_name="Request Engine",
    allowed_origins=frozenset({"https://localhost"}),
    origin_rp_ids=((ORIGIN, "localhost"),),
)


def phone_handle() -> str:
    return f"1809{uuid4().int % 10_000_000:07d}"


def native_authority(conn: PgConnection) -> UUID:
    authority_id = uuid4()
    conn.execute(
        "INSERT INTO request_engine.identity_authorities(id,kind,issuer_or_environment) "
        "VALUES(%s,'native',%s)",
        (authority_id, f"native-login-email-{authority_id}"),
    )
    return authority_id


def runtime_app(sessions: SessionFactory, authority_id: UUID) -> Any:
    return create_native_app(
        session_factory=sessions,
        native_identity_authority_id=authority_id,
        appointment_option_signing_key=b"login-email-e2e-signing-key-v1-32b",
        webauthn_policy=_POLICY,
        webauthn_decoy_key=b"k" * 32,
        native_sign_in_code_key=SIGN_IN_CODE_KEY,
    )


def independent_connection() -> PgConnection:
    return psycopg.connect(
        host=os.environ.get("PGHOST", "127.0.0.1"),
        port=os.environ.get("PGPORT", "5432"),
        dbname=os.environ.get("PGDATABASE", "request_engine_v3"),
        user=os.environ.get("PGUSER", "request_engine"),
        password=os.environ.get("PGPASSWORD", "request_engine"),
    )


def password_rows(conn: PgConnection, identity_id: UUID) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT id, status FROM request_engine.native_credentials"
        " WHERE native_identity_id = %s ORDER BY created_at",
        (identity_id,),
    ).fetchall()


async def tenant_owner(
    api: AsyncClient, conn: PgConnection, authority_id: UUID
) -> tuple[UUID, str]:
    handle = phone_handle()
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


async def passkey_only_employee(
    api: AsyncClient, organization_id: UUID, owner_token: str
) -> tuple[UUID, str]:
    """An employee who joins by invitation with a passkey and never chooses a password."""

    handle = phone_handle()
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
    return UUID(body["native_identity_id"]), str(body["session"]["access_token"])


async def claimed_root_session(client: AsyncClient) -> str:
    """Claim the installation; the root is a Platform Owner with handle root@example.test."""

    issued = await client.post("/v1/setup/sessions")
    assert issued.status_code == 201, issued.text
    setup = {"Authorization": f"Setup {issued.json()['token']}"}
    prepared = await client.post(
        "/v1/setup/native-identity",
        headers=setup,
        json={"login_handle": "root@example.test", "password": ROOT_PASSWORD},
    )
    assert prepared.status_code == 204, prepared.text
    options = (await client.post("/v1/setup/webauthn/registration-options", headers=setup)).json()[
        "public_key"
    ]
    authenticator = SoftwareAuthenticator(rp_id=options["rp"]["id"], origin="https://localhost")
    credential = authenticator.registration_credential(
        challenge=websafe_decode(options["challenge"]), public_key=options, user_verified=True
    )
    registered = await client.post(
        "/v1/setup/webauthn/registrations", headers=setup, json={"credential": credential}
    )
    assert registered.status_code == 204, registered.text
    assert (await client.post("/v1/setup/recovery-codes", headers=setup)).status_code == 201
    claimed = await client.post(
        "/v1/setup:finalize",
        headers={**setup, "Idempotency-Key": "login-email-claim"},
        json={"claim_provenance": "e2e:login-email"},
    )
    assert claimed.status_code == 201, claimed.text
    login = await client.post(
        "/auth/native/sessions",
        json={"login_handle": "root@example.test", "password": ROOT_PASSWORD},
    )
    assert login.status_code == 201, login.text
    return str(login.json()["access_token"])
