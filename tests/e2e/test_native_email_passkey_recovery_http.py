"""INV-RECOVERY-EMAIL-PASSKEY-001 and INV-RECOVERY-COOLDOWN-001 over real HTTP (ADR 0026).

A person who lost every device asks for recovery, receives an emailed single-use proof and
registers a new passkey with it. Plausible defects caught: the answer reveals whether the
account or its email exists; opening the link consumes the proof; the proof works as a
session; a rejected passkey consumes the proof or ends sessions; the proof is reusable or
outlives its expiry; old sessions survive; no durable «account recovered» fact exists; the
recovered session can change authority-bearing settings at once; the cool-down is skipped
with a fresh passkey or with the password, or enforced only in Python. Direct SQL only
creates the authority, moves clocks (time passing) and reads state; the mail provider is
the only double.
"""

import asyncio
import hashlib
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fido2.utils import websafe_decode
from httpx import ASGITransport, AsyncClient
from psycopg import Connection
from software_webauthn_authenticator import SoftwareAuthenticator

from request_engine.bootstrap.native_recovery_delivery_worker import (
    build_native_recovery_delivery_worker,
)
from request_engine.entrypoints.http.app import create_native_app
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.secrets.delivery import DeliveryOutcome, StagedRecoverySecret
from request_engine.platform.security.native_recovery_delivery import (
    NativeRecoveryDeliveryProcessor,
    PostgresNativeRecoveryDeliveryLeaseStore,
)
from request_engine.platform.security.webauthn import WebAuthnPolicy
from request_engine.platform.worker.runtime import FencedWorkerRuntime

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.security, pytest.mark.adversarial]
PgConnection = Connection[Any]
ORIGIN = "http://localhost:5173"
_POLICY = WebAuthnPolicy(
    rp_id="localhost",
    rp_name="Request Engine",
    allowed_origins=frozenset({"https://localhost"}),
    origin_rp_ids=((ORIGIN, "localhost"),),
)
PASSWORD = "a password the person will forget"
START = "/auth/native/recovery:start"
OPTIONS = "/auth/native/recovery:passkey-options"
RECOVER = "/auth/native/recovery:passkey"


class RecordingMessenger:
    def __init__(self) -> None:
        self.verifications: list[tuple[str, str]] = []

    async def send_verification(
        self, *, secret: str, destination_reference: str, idempotency_key: str
    ) -> DeliveryOutcome:
        del idempotency_key
        self.verifications.append((secret, destination_reference))
        return DeliveryOutcome.DELIVERED

    async def send_recovery(
        self, *, secret: str, destination_reference: str, idempotency_key: str
    ) -> DeliveryOutcome:
        raise AssertionError("recovery proofs are delivered by the worker")


class MemoryRecoveryDelivery:
    """The mail provider boundary: keeps what the worker would have emailed."""

    def __init__(self) -> None:
        self.secrets: dict[str, tuple[str, datetime]] = {}
        self.published: list[tuple[str, str]] = []

    async def stage(
        self, *, case_id: UUID, generation: int, secret: str, expires_at: datetime
    ) -> StagedRecoverySecret:
        reference = f"memory://native-recovery/{case_id}/{generation}"
        self.secrets.setdefault(reference, (secret, expires_at))
        retained, retained_expiry = self.secrets[reference]
        return StagedRecoverySecret(
            reference=reference,
            digest=hashlib.sha256(retained.encode()).hexdigest(),
            expires_at=retained_expiry,
            created=retained == secret,
        )

    async def discard(self, *, case_id: UUID, generation: int) -> None:
        self.secrets.pop(f"memory://native-recovery/{case_id}/{generation}", None)

    async def publish(
        self, *, reference: str, destination_reference: str, idempotency_key: str
    ) -> DeliveryOutcome:
        del idempotency_key
        self.published.append((self.secrets[reference][0], destination_reference))
        return DeliveryOutcome.DELIVERED

    async def reconcile(self, *, reference: str, idempotency_key: str) -> DeliveryOutcome | None:
        del reference, idempotency_key
        return None


def _code(response: Any) -> str:
    return str(response.json()["error"]["code"])


def _app(conn: PgConnection, sessions: SessionFactory, messenger: RecordingMessenger) -> Any:
    authority_id = uuid4()
    conn.execute(
        "INSERT INTO request_engine.identity_authorities(id,kind,issuer_or_environment) "
        "VALUES(%s,'native',%s)",
        (authority_id, f"native-email-recovery-{authority_id}"),
    )
    return create_native_app(
        session_factory=sessions,
        native_identity_authority_id=authority_id,
        appointment_option_signing_key=b"email-passkey-recovery-signing-key-32b",
        webauthn_policy=_POLICY,
        webauthn_decoy_key=b"k" * 32,
        native_recovery_messenger=messenger,
    )


async def _person_with_verified_email(
    api: AsyncClient, messenger: RecordingMessenger, handle: str, email: str
) -> tuple[UUID, dict[str, str], SoftwareAuthenticator]:
    """A person with a password, one passkey (the phone they will lose) and a verified email."""

    enrolled = await api.post(
        "/auth/native/identities", json={"login_handle": handle, "password": PASSWORD}
    )
    assert enrolled.status_code == 201, enrolled.text
    login = await api.post(
        "/auth/native/sessions", json={"login_handle": handle, "password": PASSWORD}
    )
    assert login.status_code == 201, login.text
    bearer = {"Authorization": f"Bearer {login.json()['access_token']}"}
    prepared = await api.post(
        "/auth/native/sessions/current/recovery-addresses", headers=bearer, json={"email": email}
    )
    assert prepared.status_code == 202, prepared.text
    verified = await api.post(
        "/auth/native/recovery-addresses:verify",
        json={"verification_token": messenger.verifications[-1][0]},
    )
    assert verified.status_code == 204, verified.text
    lost_phone = SoftwareAuthenticator(rp_id="localhost", origin=ORIGIN)
    options = await api.post(
        "/auth/native/sessions/current/webauthn/registration-options",
        headers={**bearer, "X-RE-WebAuthn-Origin": ORIGIN},
    )
    public_key = options.json()["public_key"]
    registered = await api.post(
        "/auth/native/sessions/current/webauthn/registrations",
        headers=bearer,
        json={
            "credential": lost_phone.registration_credential(
                challenge=websafe_decode(public_key["challenge"]), public_key=public_key
            )
        },
    )
    assert registered.status_code == 201, registered.text
    return UUID(enrolled.json()["native_identity_id"]), bearer, lost_phone


async def _emailed_proof(
    worker_sessions: SessionFactory, *, proof_ttl: timedelta | None = None
) -> tuple[str, str]:
    delivery = MemoryRecoveryDelivery()
    if proof_ttl is None:
        worker = build_native_recovery_delivery_worker(worker_sessions, delivery)
    else:
        store = PostgresNativeRecoveryDeliveryLeaseStore(worker_sessions)
        worker = FencedWorkerRuntime(
            store, NativeRecoveryDeliveryProcessor(store, delivery, proof_ttl=proof_ttl)
        )
    outcomes = await worker.run_once()
    assert len(outcomes) == 1 and len(delivery.published) == 1
    return delivery.published[0]


def _new_passkey(device: SoftwareAuthenticator, public_key: dict[str, Any]) -> dict[str, Any]:
    return device.registration_credential(
        challenge=websafe_decode(public_key["challenge"]), public_key=public_key
    )


@pytest.mark.asyncio
async def test_emailed_proof_registers_a_new_passkey_once_and_restricts_the_account(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
    e2e_worker_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    messenger = RecordingMessenger()
    app = _app(conn, e2e_session_factory, messenger)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://api.test") as api:
        identity_id, old_session, _lost_phone = await _person_with_verified_email(
            api, messenger, "+18095550101", "ana@correo.example"
        )

        # Neutral answers: nothing distinguishes a real account from a missing one.
        answers = [
            await api.post(START, json={"email": "Ana@Correo.Example"}),
            await api.post(START, json={"email": "nadie@correo.example"}),
            await api.post(START, json={"login_handle": "+18095559999"}),
            await api.post(START, json={"login_handle": "+18095550101"}),  # inside the minute
            await api.post(START, json={"email": "not-an-email"}),
        ]
        assert {answer.status_code for answer in answers} == {202}
        assert {answer.content for answer in answers} == {b""}
        assert {answer.headers["cache-control"] for answer in answers} == {"no-store"}
        assert (await api.post(START, json={})).status_code == 422
        both = await api.post(
            START, json={"email": "ana@correo.example", "login_handle": "+18095550101"}
        )
        assert both.status_code == 422
        assert conn.execute(
            "SELECT native_identity_id, status "
            "FROM request_engine.native_recovery_delivery_requests"
        ).fetchall() == [(identity_id, "pending")]

        proof, destination = await _emailed_proof(e2e_worker_session_factory)
        assert destination == "ana@correo.example"
        lifetime = conn.execute(
            "SELECT expires_at - created_at FROM request_engine.native_recovery_intents "
            "WHERE native_identity_id = %s AND status = 'pending'",
            (identity_id,),
        ).fetchone()
        assert lifetime is not None and lifetime[0] <= timedelta(minutes=15)

        # The proof is not a session, and opening the link consumes nothing.
        as_bearer = await api.get(
            "/auth/native/sessions/current", headers={"Authorization": f"Bearer {proof}"}
        )
        assert as_bearer.status_code == 401
        garbage = await api.post(OPTIONS, json={"recovery_token": f"{uuid4()}.{'z' * 43}"})
        assert garbage.status_code == 401
        headers = {"X-RE-WebAuthn-Origin": ORIGIN}
        opened = await api.post(OPTIONS, headers=headers, json={"recovery_token": proof})
        assert opened.status_code == 200, opened.text
        reopened = await api.post(OPTIONS, headers=headers, json={"recovery_token": proof})
        assert reopened.status_code == 200, reopened.text
        selection = reopened.json()["public_key"]["authenticatorSelection"]
        assert selection["userVerification"] == "required"
        assert selection["residentKey"] == "required"
        new_phone = SoftwareAuthenticator(rp_id="localhost", origin=ORIGIN)

        # A passkey for the replaced ceremony, or a forged one, changes nothing.
        stale = await api.post(
            RECOVER,
            json={
                "recovery_token": proof,
                "enrollment_handle": opened.json()["enrollment_handle"],
                "credential": _new_passkey(new_phone, opened.json()["public_key"]),
            },
        )
        assert stale.status_code == 422 and _code(stale) == "passkey_enrollment_invalid"
        mismatched = await api.post(
            RECOVER,
            json={
                "recovery_token": proof,
                "enrollment_handle": reopened.json()["enrollment_handle"],
                "credential": _new_passkey(new_phone, opened.json()["public_key"]),
            },
        )
        assert mismatched.status_code == 422
        assert conn.execute(
            "SELECT status FROM request_engine.native_recovery_intents "
            "WHERE native_identity_id = %s",
            (identity_id,),
        ).fetchall() == [("pending",)]
        still_signed_in = await api.get("/auth/native/sessions/current", headers=old_session)
        assert still_signed_in.status_code == 200

        body = {
            "recovery_token": proof,
            "enrollment_handle": reopened.json()["enrollment_handle"],
            "credential": _new_passkey(new_phone, reopened.json()["public_key"]),
            "friendly_name": "Teléfono nuevo",
        }
        recovered = await api.post(RECOVER, json=body)
        assert recovered.status_code == 201, recovered.text
        assert recovered.headers["cache-control"] == "no-store"
        result = recovered.json()
        assert result["native_identity_id"] == str(identity_id)
        assert result["login_handle"] == "+18095550101"
        assert result["recovery_restricted"] is True
        recovered_at = datetime.fromisoformat(result["recovered_at"])
        assert datetime.fromisoformat(result["restricted_until"]) == recovered_at + timedelta(
            hours=24
        )
        session = {"Authorization": f"Bearer {result['access_token']}"}

        # Authoritative state: one durable fact, proof consumed, every old session ended,
        # nothing the person already had was destroyed.
        assert conn.execute(
            "SELECT id, event_kind, recovery_method FROM "
            "request_engine.native_identity_recovery_facts WHERE native_identity_id = %s",
            (identity_id,),
        ).fetchall() == [(UUID(result["recovery_fact_id"]), "recovery_started", "email_passkey")]
        assert conn.execute(
            "SELECT status FROM request_engine.native_recovery_intents "
            "WHERE native_identity_id = %s",
            (identity_id,),
        ).fetchall() == [("consumed",)]
        assert (
            await api.get("/auth/native/sessions/current", headers=old_session)
        ).status_code == 401
        assert conn.execute(
            "SELECT (SELECT count(*) FROM request_engine.native_credentials "
            "         WHERE native_identity_id = %(i)s AND status = 'active'), "
            "       (SELECT count(*) FROM request_engine.webauthn_credentials "
            "         WHERE native_identity_id = %(i)s AND status = 'active'), "
            "       (SELECT count(*) FROM request_engine.native_sessions "
            "         WHERE native_identity_id = %(i)s AND status = 'active')",
            {"i": identity_id},
        ).fetchone() == (1, 2, 1)

        # Single use.
        replay = await api.post(RECOVER, json=body)
        assert replay.status_code in {401, 422}
        assert (
            await api.post(OPTIONS, headers=headers, json={"recovery_token": proof})
        ).status_code == 401
        by_password = await api.post(
            "/auth/native/password:recover",
            json={"recovery_token": proof, "new_password": "another forgotten password"},
        )
        assert by_password.status_code == 401

        # The recovered session is real but restricted: sensitive changes are refused.
        current = await api.get("/auth/native/sessions/current", headers=session)
        assert current.status_code == 200, current.text
        assert current.json()["recovery_restricted"] is True
        assert current.json()["authentication_assurance"] == "phishing_resistant"
        new_address = await api.post(
            "/auth/native/sessions/current/recovery-addresses",
            headers=session,
            json={"email": "intruso@correo.example"},
        )
        assert new_address.status_code == 403
        assert _code(new_address) == "recovery_completion_required"
        passkeys = (
            await api.get("/auth/native/sessions/current/webauthn/credentials", headers=session)
        ).json()["credentials"]
        removal = await api.delete(
            f"/auth/native/sessions/current/webauthn/credentials/{passkeys[0]['credential_id']}",
            headers=session,
        )
        assert removal.status_code == 403 and _code(removal) == "recovery_completion_required"
        codes = await api.post("/auth/native/sessions/current/recovery-codes", headers=session)
        assert codes.status_code == 403

        # Cool-down: neither the brand-new passkey nor the password ends the restriction.
        readiness = await api.get(
            "/auth/native/sessions/current/recovery-readiness", headers=session
        )
        assert readiness.json()["recovery_state"] == "recovery_restricted"
        assert readiness.json()["last_recovery_method"] == "email_passkey"
        assert datetime.fromisoformat(readiness.json()["cooldown_until"]) == (
            recovered_at + timedelta(hours=24)
        )
        complete = "/auth/native/sessions/current/recovery:complete"
        early = await api.post(complete, headers=session)
        assert early.status_code == 403 and _code(early) == "recovery_cooldown_active"
        early_password = await api.post(complete, headers=session, json={"password": PASSWORD})
        assert early_password.status_code == 403
        assert _code(early_password) == "recovery_cooldown_active"
        # PostgreSQL refuses on its own, and fails closed on a nonsensical cool-down.
        assert conn.execute(
            "SELECT request_auth.complete_native_recovery(%s, 86400), "
            "       request_auth.complete_native_recovery(%s, NULL), "
            "       request_auth.complete_native_recovery(%s, -1)",
            (identity_id, identity_id, identity_id),
        ).fetchone() == (False, False, False)
        assert conn.execute(
            "SELECT state FROM request_engine.native_identity_recovery_state "
            "WHERE native_identity_id = %s",
            (identity_id,),
        ).fetchone() == ("recovery_restricted",)

        # A day later the same person completes recovery with the passkey.
        conn.execute(
            "UPDATE request_engine.native_identity_recovery_state "
            "SET last_recovered_at = last_recovered_at - interval '24 hours 1 minute' "
            "WHERE native_identity_id = %s",
            (identity_id,),
        )
        later = await api.post(complete, headers=session)
        assert later.status_code == 200, later.text
        assert later.json()["recovery_state"] == "normal"
        assert later.json()["cooldown_until"] is None

        operations = {
            path: app.openapi()["paths"][path]["post"]["operationId"]
            for path in (START, OPTIONS, RECOVER)
        }
        assert operations == {
            START: "nativeRecoveryStart",
            OPTIONS: "nativeRecoveryPasskeyOptions",
            RECOVER: "nativeRecoveryPasskeyRegister",
        }


@pytest.mark.asyncio
async def test_an_expired_proof_recovers_nothing(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
    e2e_worker_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    messenger = RecordingMessenger()
    app = _app(conn, e2e_session_factory, messenger)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://api.test") as api:
        identity_id, old_session, _lost_phone = await _person_with_verified_email(
            api, messenger, "+18095550303", "luis@correo.example"
        )
        assert (await api.post(START, json={"login_handle": "+18095550303"})).status_code == 202
        # Proofs are immutable, so expiry is real time: a deployment-shortened lifetime
        # elapses between opening the page and touching the sensor.
        proof, _destination = await _emailed_proof(
            e2e_worker_session_factory, proof_ttl=timedelta(seconds=4)
        )
        headers = {"X-RE-WebAuthn-Origin": ORIGIN}
        opened = await api.post(OPTIONS, headers=headers, json={"recovery_token": proof})
        assert opened.status_code == 200, opened.text
        remaining = conn.execute(
            "SELECT extract(epoch FROM expires_at - clock_timestamp()) "
            "FROM request_engine.native_recovery_intents WHERE native_identity_id = %s",
            (identity_id,),
        ).fetchone()
        assert remaining is not None
        await asyncio.sleep(max(0.0, float(remaining[0])) + 0.2)
        late = await api.post(
            RECOVER,
            json={
                "recovery_token": proof,
                "enrollment_handle": opened.json()["enrollment_handle"],
                "credential": _new_passkey(
                    SoftwareAuthenticator(rp_id="localhost", origin=ORIGIN),
                    opened.json()["public_key"],
                ),
            },
        )
        assert late.status_code == 401
        assert (
            await api.post(OPTIONS, headers=headers, json={"recovery_token": proof})
        ).status_code == 401
        assert (
            await api.get("/auth/native/sessions/current", headers=old_session)
        ).status_code == 200
        assert conn.execute(
            "SELECT (SELECT count(*) FROM request_engine.native_identity_recovery_facts "
            "         WHERE native_identity_id = %(i)s), "
            "       (SELECT count(*) FROM request_engine.webauthn_credentials "
            "         WHERE native_identity_id = %(i)s)",
            {"i": identity_id},
        ).fetchone() == (0, 1)
