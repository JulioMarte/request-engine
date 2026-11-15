"""INV-PASSKEY-FIRST-ENROLLMENT-001 over the real control-plane and runtime apps (ADR 0026).

An invited owner and an invited employee create their account with the screen lock of
their device and never choose a password. Plausible defects caught: the ceremony opens
without a valid invitation; a replaced, replayed or foreign enrollment handle still
enrolls; a rejected passkey consumes the invitation; a password row is created anyway; the
session is not phishing-resistant; two simultaneous completions both create an account; a
passkey-only owner cannot create or control a business; the staff invitation is consumed
by identity creation; the last passkey of a password-less account becomes removable
because a recovery email exists; the routes are cacheable or missing from OpenAPI.
Direct SQL only installs the authority/instance, holds one row lock to synchronize the
race, and reads state.
"""

import asyncio
import os
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from fido2.utils import websafe_decode
from httpx import ASGITransport, AsyncClient
from psycopg import Connection
from software_webauthn_authenticator import SoftwareAuthenticator

from request_engine.entrypoints.http.app import create_native_app
from request_engine.entrypoints.http.platform_control_app import create_platform_control_app
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.secrets.delivery import DeliveryOutcome
from request_engine.platform.security.webauthn import WebAuthnPolicy

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.security, pytest.mark.adversarial]
PgConnection = Connection[Any]
LOCAL = "http://localhost:5173"
TUNNEL = "https://citas-test.quisqueyatech.com"
_POLICY = WebAuthnPolicy(
    rp_id="localhost",
    rp_name="Request Engine",
    allowed_origins=frozenset({"https://localhost"}),
    origin_rp_ids=((LOCAL, "localhost"), (TUNNEL, "citas-test.quisqueyatech.com")),
)
ROOT_PASSWORD = "root platform proof password"
ANDROID_CHROME = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Mobile Safari/537.36"
)
ACCOUNT_OPTIONS = "/v1/account-invitations:passkey-options"
ACCOUNT_ENROLL = "/v1/account-invitations:enroll-passkey"
STAFF_OPTIONS = "/v1/staff/invitations:passkey-options"
STAFF_ENROLL = "/v1/staff/invitations:enroll-passkey"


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
        raise AssertionError("enrollment never sends a recovery proof")


def _independent_connection() -> PgConnection:
    return psycopg.connect(
        host=os.environ.get("PGHOST", "127.0.0.1"),
        port=os.environ.get("PGPORT", "5432"),
        dbname=os.environ.get("PGDATABASE", "request_engine_v3"),
        user=os.environ.get("PGUSER", "request_engine"),
        password=os.environ.get("PGPASSWORD", "request_engine"),
    )


def _code(response: Any) -> str:
    return str(response.json()["error"]["code"])


async def _claimed_root_session(client: AsyncClient) -> str:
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
        headers={**setup, "Idempotency-Key": "passkey-first-claim"},
        json={"claim_provenance": "e2e:passkey-first"},
    )
    assert claimed.status_code == 201, claimed.text
    login = await client.post(
        "/auth/native/sessions",
        json={"login_handle": "root@example.test", "password": ROOT_PASSWORD},
    )
    assert login.status_code == 201, login.text
    return str(login.json()["access_token"])


async def _owner_invitation(cp: AsyncClient, root_token: str, key: str) -> str:
    created = await cp.post(
        "/v1/platform/account-invitations",
        headers={"Authorization": f"Bearer {root_token}", "Idempotency-Key": key},
        json={
            "delivery": "shared_code",
            "max_organizations": 1,
            "provenance_reference": "sales:whatsapp:+18095550101",
        },
    )
    assert created.status_code == 201, created.text
    return str(created.json()["invitation_token"])


async def _options(api: AsyncClient, path: str, token: str, login: str, origin: str = LOCAL) -> Any:
    return await api.post(
        path,
        headers={"X-RE-WebAuthn-Origin": origin},
        json={"invitation_token": token, "login_handle": login},
    )


def _credential(device: SoftwareAuthenticator, public_key: dict[str, Any]) -> dict[str, Any]:
    return device.registration_credential(
        challenge=websafe_decode(public_key["challenge"]), public_key=public_key
    )


def _apps(
    conn: PgConnection,
    runtime_sessions: SessionFactory,
    read_sessions: SessionFactory,
    control_sessions: SessionFactory,
    messenger: RecordingMessenger,
) -> tuple[Any, Any]:
    authority_id = uuid4()
    conn.execute(
        "INSERT INTO request_engine.identity_authorities(id,kind,issuer_or_environment) "
        "VALUES(%s,'native',%s)",
        (authority_id, f"native-passkey-first-{authority_id}"),
    )
    conn.execute(
        "INSERT INTO request_engine.platform_instance "
        "(id,built_in_native_authority_id,built_in_workload_authority_id) VALUES(%s,%s,%s)",
        (uuid4(), authority_id, uuid4()),
    )
    control = create_platform_control_app(
        auth_session_factory=runtime_sessions,
        platform_read_session_factory=read_sessions,
        platform_write_session_factory=control_sessions,
        native_authority_id=authority_id,
        webauthn_decoy_key=b"s" * 32,
    )
    runtime = create_native_app(
        session_factory=runtime_sessions,
        native_identity_authority_id=authority_id,
        appointment_option_signing_key=b"passkey-first-enrollment-signing-key-32b",
        webauthn_policy=_POLICY,
        webauthn_decoy_key=b"k" * 32,
        native_recovery_messenger=messenger,
    )
    return control, runtime


@pytest.mark.asyncio
async def test_invited_owner_and_staff_enroll_with_a_passkey_and_no_password(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
    platform_read_session_factory: SessionFactory,
    platform_control_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    messenger = RecordingMessenger()
    control, runtime = _apps(
        conn,
        e2e_session_factory,
        platform_read_session_factory,
        platform_control_session_factory,
        messenger,
    )
    async with (
        AsyncClient(transport=ASGITransport(app=control), base_url="https://control.test") as cp,
        AsyncClient(transport=ASGITransport(app=runtime), base_url="https://api.test") as api,
    ):
        root_token = await _claimed_root_session(cp)
        token = await _owner_invitation(cp, root_token, "owner-1")
        phone = SoftwareAuthenticator(rp_id="localhost", origin=LOCAL)

        # The ceremony exists only for a real, pending invitation, on an allowed origin.
        unknown = await _options(api, ACCOUNT_OPTIONS, "x" * 43, "+18095550101")
        assert unknown.status_code == 422 and _code(unknown) == "account_invitation_invalid"
        selector = await api.post(
            ACCOUNT_OPTIONS,
            headers={"X-RE-Organization-ID": str(uuid4())},
            json={"invitation_token": token, "login_handle": "+18095550101"},
        )
        assert selector.status_code == 400
        foreign_origin = await _options(
            api, ACCOUNT_OPTIONS, token, "+18095550101", origin="https://evil.example"
        )
        assert foreign_origin.status_code == 403
        assert _code(foreign_origin) == "webauthn_origin_not_allowed"

        first = await _options(api, ACCOUNT_OPTIONS, token, " +18095550101 ")
        assert first.status_code == 200, first.text
        assert first.headers["cache-control"] == "no-store"
        public_key = first.json()["public_key"]
        assert public_key["rp"]["id"] == "localhost"
        assert public_key["user"]["name"] == "+18095550101"
        selection = public_key["authenticatorSelection"]
        assert selection["userVerification"] == "required"
        assert selection["residentKey"] == "required"
        assert "authenticatorAttachment" not in selection
        stale_body = {
            "invitation_token": token,
            "enrollment_handle": first.json()["enrollment_handle"],
            "credential": _credential(phone, public_key),
        }

        # Asking again replaces the handle: the first one is dead.
        second = await _options(api, ACCOUNT_OPTIONS, token, "+18095550101")
        assert second.status_code == 200, second.text
        stale = await api.post(ACCOUNT_ENROLL, json=stale_body)
        assert stale.status_code == 422 and _code(stale) == "passkey_enrollment_invalid"
        live_handle = second.json()["enrollment_handle"]
        live_key = second.json()["public_key"]

        # A passkey signed for another ceremony's challenge is refused...
        mismatched = await api.post(
            ACCOUNT_ENROLL,
            json={**stale_body, "enrollment_handle": live_handle},
        )
        assert mismatched.status_code == 422 and _code(mismatched) == "passkey_enrollment_invalid"
        # ...and so is a live handle presented with a different invitation code.
        other_token = await _owner_invitation(cp, root_token, "owner-other")
        crossed = await api.post(
            ACCOUNT_ENROLL,
            json={
                "invitation_token": other_token,
                "enrollment_handle": live_handle,
                "credential": _credential(phone, live_key),
            },
        )
        assert crossed.status_code == 422 and _code(crossed) == "passkey_enrollment_invalid"
        bad_email = await api.post(
            ACCOUNT_ENROLL,
            json={
                "invitation_token": token,
                "enrollment_handle": live_handle,
                "credential": _credential(phone, live_key),
                "recovery_email": "not-an-email",
            },
        )
        assert bad_email.status_code == 422 and _code(bad_email) == "recovery_address_invalid"
        # None of the refusals consumed anything.
        assert conn.execute(
            "SELECT status FROM request_engine.account_invitations ORDER BY created_at"
        ).fetchall() == [("pending",), ("pending",)]
        assert conn.execute(
            "SELECT count(*) FROM request_engine.native_identities WHERE login_handle = %s",
            ("+18095550101",),
        ).fetchone() == (0,)

        enroll_body = {
            "invitation_token": token,
            "enrollment_handle": live_handle,
            "credential": _credential(phone, live_key),
            "recovery_email": "Duena@Correo.Example",
        }
        enrolled = await api.post(
            ACCOUNT_ENROLL, headers={"User-Agent": ANDROID_CHROME}, json=enroll_body
        )
        assert enrolled.status_code == 201, enrolled.text
        assert enrolled.headers["cache-control"] == "no-store"
        account = enrolled.json()
        identity_id = UUID(account["native_identity_id"])
        assert account["login_handle"] == "+18095550101"
        assert account["organization_creation"]["remaining"] == 1
        assert account["recovery_email_status"] == "verification_sent"
        assert account["session"]["authentication_assurance"] == "phishing_resistant"
        owner = {"Authorization": f"Bearer {account['session']['access_token']}"}

        # Authoritative state: an identity with a passkey and NO password; invitation used.
        assert conn.execute(
            "SELECT count(*) FROM request_engine.native_credentials WHERE native_identity_id = %s",
            (identity_id,),
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT friendly_name, rp_id, user_verified, status "
            "FROM request_engine.webauthn_credentials WHERE native_identity_id = %s",
            (identity_id,),
        ).fetchall() == [("Android · Chrome", "localhost", True, "active")]
        assert conn.execute(
            "SELECT status, native_identity_id FROM request_engine.account_invitations "
            "WHERE native_identity_id IS NOT NULL"
        ).fetchall() == [("accepted", identity_id)]
        assert [address for _secret, address in messenger.verifications] == ["duena@correo.example"]
        current = await api.get("/auth/native/sessions/current", headers=owner)
        assert current.status_code == 200, current.text
        assert current.json()["authentication_methods"] == ["webauthn"]
        assert current.json()["authentication_assurance"] == "phishing_resistant"
        assert current.json()["user_verified"] is True
        assert current.json()["recovery_restricted"] is False

        # Single use: the same request, and a new ceremony for the used code, are refused.
        replay = await api.post(ACCOUNT_ENROLL, json=enroll_body)
        assert replay.status_code == 422 and _code(replay) == "passkey_enrollment_invalid"
        used = await _options(api, ACCOUNT_OPTIONS, token, "+18095550102")
        assert used.status_code == 422 and _code(used) == "account_invitation_invalid"
        # A taken login handle is refused at completion and leaves the other code pending.
        taken = await _options(api, ACCOUNT_OPTIONS, other_token, "+18095550101")
        assert taken.status_code == 200, taken.text
        clash = await api.post(
            ACCOUNT_ENROLL,
            json={
                "invitation_token": other_token,
                "enrollment_handle": taken.json()["enrollment_handle"],
                "credential": _credential(
                    SoftwareAuthenticator(rp_id="localhost", origin=LOCAL),
                    taken.json()["public_key"],
                ),
            },
        )
        assert clash.status_code == 409 and _code(clash) == "account_login_unavailable"
        assert conn.execute(
            "SELECT count(*) FROM request_engine.account_invitations WHERE status = 'pending'"
        ).fetchone() == (1,)

        # The passkey-only owner signs in again with the passkey, creates the business and
        # controls it (INV-CONTROL-001: a passkey is an accepted authentication path).
        login_options = await api.post(
            "/auth/native/webauthn/authentication-options",
            headers={"X-RE-WebAuthn-Origin": LOCAL},
            json={},
        )
        signed_in = await api.post(
            "/auth/native/webauthn/sessions",
            json={
                "credential": phone.authentication_credential(
                    challenge=websafe_decode(login_options.json()["public_key"]["challenge"])
                )
            },
        )
        assert signed_in.status_code == 201, signed_in.text
        business = await api.post(
            "/v1/me/organizations",
            headers={**owner, "Idempotency-Key": "wizard-1"},
            json={"display_name": "Clínica Sonrisa"},
        )
        assert business.status_code == 201, business.text
        organization_id = business.json()["organization_id"]
        tenant = {**owner, "X-RE-Organization-ID": organization_id}
        authority = await api.get("/v1/me/authority", headers=tenant)
        assert authority.status_code == 200, authority.text
        assert "staff.invite" in set(authority.json()["capabilities"])
        with conn.transaction():
            # Tenant rows are under RLS: read them inside the tenant's own context.
            conn.execute(
                "SELECT set_config('request_engine.organization_id', %s, true)",
                (organization_id,),
            )
            assert conn.execute(
                "SELECT request_engine.principal_is_effective_tenant_controller(%s, %s)",
                (organization_id, business.json()["controller_principal_id"]),
            ).fetchone() == (True,)

        # Lock-out guard (ADR 0025, kept by ADR 0026): the only credential of a
        # password-less account stays, with or without a verified recovery email.
        passkeys = (
            await api.get("/auth/native/sessions/current/webauthn/credentials", headers=owner)
        ).json()["credentials"]
        assert [row["revocable"] for row in passkeys] == [False]
        only_passkey = (
            f"/auth/native/sessions/current/webauthn/credentials/{passkeys[0]['credential_id']}"
        )
        refused = await api.delete(only_passkey, headers=owner)
        assert refused.status_code == 409 and _code(refused) == "passkey_last_credential"
        verified = await api.post(
            "/auth/native/recovery-addresses:verify",
            json={"verification_token": messenger.verifications[0][0]},
        )
        assert verified.status_code == 204, verified.text
        readiness = await api.get("/auth/native/sessions/current/recovery-readiness", headers=owner)
        assert readiness.status_code == 200, readiness.text
        assert readiness.json()["has_password"] is False
        assert readiness.json()["verified_recovery_addresses"] == 1
        assert readiness.json()["cooldown_until"] is None
        # The app reads readiness from the CONTROL plane: it must say the same (it answered
        # null for both before the sign-in methods reader was composed there, 2026-11-15).
        on_control = await cp.get("/auth/native/sessions/current/recovery-readiness", headers=owner)
        assert on_control.status_code == 200, on_control.text
        assert on_control.json()["has_password"] is False
        assert on_control.json()["verified_recovery_addresses"] == 1
        still_refused = await api.delete(only_passkey, headers=owner)
        assert still_refused.status_code == 409
        assert _code(still_refused) == "passkey_last_credential"

        # Staff: the owner invites by link; the employee creates the identity with a
        # passkey and then accepts with the returned session.
        invited = await api.post(
            "/v1/staff/invitations",
            headers={**tenant, "Idempotency-Key": "staff-1"},
            json={
                "delivery": "link",
                "recipient_phone_e164": "+18095550202",
                "provenance_reference": "owner:whatsapp",
            },
        )
        assert invited.status_code in {200, 201}, invited.text
        staff_token = invited.json()["acceptance_token"]
        invitation_id = invited.json()["invitation_id"]
        forged = f"{invitation_id}.{'y' * 43}"
        refused_staff = await _options(api, STAFF_OPTIONS, forged, "+18095550202")
        assert refused_staff.status_code == 422
        assert _code(refused_staff) == "staff_invitation_invalid"
        staff_options = await _options(api, STAFF_OPTIONS, staff_token, "+18095550202", TUNNEL)
        assert staff_options.status_code == 200, staff_options.text
        assert staff_options.json()["public_key"]["rp"]["id"] == "citas-test.quisqueyatech.com"
        laptop = SoftwareAuthenticator(rp_id="citas-test.quisqueyatech.com", origin=TUNNEL)
        staff_body = {
            "invitation_token": staff_token,
            "enrollment_handle": staff_options.json()["enrollment_handle"],
            "credential": _credential(laptop, staff_options.json()["public_key"]),
            "friendly_name": "  Computadora   recepción ",
        }
        # A handle opened for the staff invitation cannot enroll an owner account.
        wrong_path = await api.post(
            ACCOUNT_ENROLL, json={**staff_body, "invitation_token": other_token}
        )
        assert wrong_path.status_code == 422 and _code(wrong_path) == "passkey_enrollment_invalid"
        staff = await api.post(STAFF_ENROLL, json=staff_body)
        assert staff.status_code == 201, staff.text
        assert staff.json()["recovery_email_status"] == "not_provided"
        assert staff.json()["invitation_id"] == invitation_id
        staff_identity = UUID(staff.json()["native_identity_id"])
        assert conn.execute(
            "SELECT (SELECT count(*) FROM request_engine.native_credentials c "
            "         WHERE c.native_identity_id = i.id), "
            "       (SELECT w.friendly_name FROM request_engine.webauthn_credentials w "
            "         WHERE w.native_identity_id = i.id) "
            "FROM request_engine.native_identities i WHERE i.id = %s",
            (staff_identity,),
        ).fetchone() == (0, "Computadora recepción")
        replayed = await api.post(STAFF_ENROLL, json=staff_body)
        assert replayed.status_code == 422 and _code(replayed) == "passkey_enrollment_invalid"
        # Identity creation did not consume the invitation: acceptance does, as before.
        accepted = await api.post(
            f"/v1/staff/invitations/{invitation_id}:accept",
            headers={"Authorization": f"Bearer {staff.json()['session']['access_token']}"},
            json={"token": staff_token},
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["status"] == "accepted"
        after = await _options(api, STAFF_OPTIONS, staff_token, "+18095550203")
        assert after.status_code == 422 and _code(after) == "staff_invitation_invalid"

        operations = {
            path: runtime.openapi()["paths"][path]["post"]["operationId"]
            for path in (ACCOUNT_OPTIONS, ACCOUNT_ENROLL, STAFF_OPTIONS, STAFF_ENROLL)
        }
        assert operations == {
            ACCOUNT_OPTIONS: "account_invitation_passkey_options",
            ACCOUNT_ENROLL: "account_invitation_enroll_passkey",
            STAFF_OPTIONS: "staff_invitation_passkey_options",
            STAFF_ENROLL: "staff_invitation_enroll_passkey",
        }


@pytest.mark.concurrency
@pytest.mark.asyncio
async def test_two_simultaneous_completions_consume_the_invitation_once(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
    platform_read_session_factory: SessionFactory,
    platform_control_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    control, runtime = _apps(
        conn,
        e2e_session_factory,
        platform_read_session_factory,
        platform_control_session_factory,
        RecordingMessenger(),
    )
    async with (
        AsyncClient(transport=ASGITransport(app=control), base_url="https://control.test") as cp,
        AsyncClient(transport=ASGITransport(app=runtime), base_url="https://api.test") as api,
    ):
        token = await _owner_invitation(cp, await _claimed_root_session(cp), "race-1")
        options = await _options(api, ACCOUNT_OPTIONS, token, "+18095550909")
        assert options.status_code == 200, options.text
        body = {
            "invitation_token": token,
            "enrollment_handle": options.json()["enrollment_handle"],
            "credential": _credential(
                SoftwareAuthenticator(rp_id="localhost", origin=LOCAL),
                options.json()["public_key"],
            ),
        }
        # Deterministic synchronization: an independent transaction holds the invitation
        # row, both completions queue behind it, and only then are they released together.
        blocker = _independent_connection()
        try:
            blocker.execute(
                "SELECT id FROM request_engine.account_invitations WHERE status = 'pending' "
                "FOR UPDATE"
            )
            first = asyncio.create_task(api.post(ACCOUNT_ENROLL, json=body))
            second = asyncio.create_task(api.post(ACCOUNT_ENROLL, json=body))
            waiting: Any = None
            for _ in range(200):
                waiting = conn.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                    "AND query LIKE '%enroll_account_invitation_with_passkey%'"
                ).fetchone()
                if waiting == (2,):
                    break
                await asyncio.sleep(0.05)
            assert waiting == (2,), "both completions must be queued on the invitation row"
            blocker.commit()
            responses = await asyncio.gather(first, second)
        finally:
            blocker.close()
        assert sorted(response.status_code for response in responses) == [201, 422]
        loser = next(response for response in responses if response.status_code == 422)
        assert _code(loser) == "account_invitation_invalid"
        assert conn.execute(
            "SELECT (SELECT count(*) FROM request_engine.native_identities "
            "         WHERE login_handle = '+18095550909'), "
            "       (SELECT count(*) FROM request_engine.account_entitlements), "
            "       (SELECT count(*) FROM request_engine.account_invitation_facts "
            "         WHERE action = 'accept'), "
            "       (SELECT count(*) FROM request_engine.webauthn_credentials w "
            "          JOIN request_engine.native_identities i ON i.id = w.native_identity_id "
            "         WHERE i.login_handle = '+18095550909')"
        ).fetchone() == (1, 1, 1, 1)
