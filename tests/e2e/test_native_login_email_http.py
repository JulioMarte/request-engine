"""INV-NATIVE-LOGIN-EMAIL-001 over real HTTP and PostgreSQL 18 (ADR 0029).

A clinic owner sets up the account with «email and password» first; the phone-digit login
handle (needed by the WhatsApp sign-in code) stays the same. Plausible defects caught: the
email is not accepted at password sign-in (runtime or control plane) or the phone handle
stops working; a taken email still creates the identity, consumes the invitation or grants
the entitlement; an invalid email is stored or creates anything; the email shadows or is
shadowed by somebody's login handle; password:set with an email writes one without the
other; recovery-readiness does not show it; an account without email changes behaviour;
the WhatsApp code start stops working for the phone handle; a Platform Owner can sign in by
an alias; the definer attaches an alias to an existing identity outside the creating
transaction; two simultaneous claims of one email both win. Direct SQL only creates the
authority and the platform instance, probes the definer backstop, plants an alias on a
platform-bound identity (to prove the sign-in read ignores it), races two definer
transactions and reads state.
"""

import threading
import time
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from psycopg import Connection

from request_engine.entrypoints.http.platform_control_app import create_platform_control_app
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_auth import hash_password

from .native_login_email_support import (
    OWNER_PASSWORD,
    ROOT_PASSWORD,
    claimed_root_session,
    independent_connection,
    native_authority,
    passkey_only_employee,
    password_rows,
    phone_handle,
    runtime_app,
    tenant_owner,
)

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.security, pytest.mark.adversarial]
PgConnection = Connection[Any]
SESSIONS = "/auth/native/sessions"
ENROLL = "/v1/account-invitations:enroll"
READINESS = "/auth/native/sessions/current/recovery-readiness"
SET = "/auth/native/password:set"
PASSWORD = "clave del consultorio 2026"
NEW_PASSWORD = "mi clave larga de respaldo 2026"


def _code(response: Any) -> str:
    return str(response.json()["error"]["code"])


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _sign_in(client: AsyncClient, name: str, password: str) -> Any:
    return await client.post(SESSIONS, json={"login_handle": name, "password": password})


def _identity_by_handle(conn: PgConnection, handle: str) -> UUID | None:
    row = conn.execute(
        "SELECT id FROM request_engine.native_identities WHERE login_handle = %s", (handle,)
    ).fetchone()
    return None if row is None else UUID(str(row[0]))


def _alias_rows(conn: PgConnection, email: str) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT native_identity_id FROM request_engine.native_login_emails WHERE login_email = %s",
        (email,),
    ).fetchall()


@pytest.mark.asyncio
async def test_invited_owner_signs_in_by_email_or_phone_and_a_taken_email_creates_nothing(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
    platform_read_session_factory: SessionFactory,
    platform_control_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    authority_id = native_authority(conn)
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
        webauthn_decoy_key=b"s" * 32,
    )
    runtime = runtime_app(e2e_session_factory, authority_id)
    async with (
        AsyncClient(transport=ASGITransport(app=control), base_url="https://control.test") as cp,
        AsyncClient(transport=ASGITransport(app=runtime), base_url="https://api.test") as api,
    ):
        root_token = await claimed_root_session(cp)

        async def invitation(key: str) -> str:
            created = await cp.post(
                "/v1/platform/account-invitations",
                headers={**_bearer(root_token), "Idempotency-Key": key},
                json={
                    "delivery": "shared_code",
                    "max_organizations": 1,
                    "provenance_reference": "sales:whatsapp",
                },
            )
            assert created.status_code == 201, created.text
            return str(created.json()["invitation_token"])

        # 1. Email and password first; the login handle stays the phone digits.
        phone = phone_handle()
        enrolled = await api.post(
            ENROLL,
            json={
                "invitation_token": await invitation("inv-a"),
                "login_handle": phone,
                "password": PASSWORD,
                "login_email": "  Dra.Perez@Clinica.Example ",
            },
        )
        assert enrolled.status_code == 201, enrolled.text
        assert enrolled.json()["login_handle"] == phone
        assert enrolled.json()["login_email"] == "dra.perez@clinica.example"
        identity_id = UUID(enrolled.json()["native_identity_id"])
        assert conn.execute(
            "SELECT event_kind, login_email, source, session_id"
            " FROM request_engine.native_login_email_facts WHERE native_identity_id = %s",
            (identity_id,),
        ).fetchall() == [
            ("login_email_set", "dra.perez@clinica.example", "invitation_enrollment", None)
        ]

        # Password sign-in by email (any case) and by phone, on both planes.
        by_email = await _sign_in(api, "DRA.PEREZ@clinica.example", PASSWORD)
        assert by_email.status_code == 201, by_email.text
        assert (await _sign_in(api, phone, PASSWORD)).status_code == 201
        on_control = await _sign_in(cp, "dra.perez@clinica.example", PASSWORD)
        assert on_control.status_code == 201, on_control.text
        email_token = str(by_email.json()["access_token"])
        session_identity = conn.execute(
            "SELECT native_identity_id FROM request_engine.native_sessions WHERE id = %s",
            (UUID(email_token.split(".")[0]),),
        ).fetchone()
        assert session_identity == (identity_id,)

        # Same neutral 401 for a wrong password by email and an unknown email.
        wrong = await _sign_in(api, "dra.perez@clinica.example", "not the password at all")
        unknown = await _sign_in(api, "nadie@clinica.example", PASSWORD)
        assert wrong.status_code == unknown.status_code == 401
        assert wrong.json() == unknown.json()
        assert _code(wrong) == "credential_invalid"

        # recovery-readiness shows it on both planes.
        for client in (api, cp):
            readiness = await client.get(READINESS, headers=_bearer(email_token))
            assert readiness.status_code == 200, readiness.text
            assert readiness.json()["login_email"] == "dra.perez@clinica.example"
            assert readiness.json()["has_password"] is True

        # The WhatsApp code start still works for the phone handle (a challenge is opened).
        started = await api.post("/auth/native/sign-in-code:start", json={"login_handle": phone})
        assert started.status_code == 202, started.text
        assert conn.execute(
            "SELECT count(*) FROM request_engine.native_sign_in_code_challenges"
            " WHERE native_identity_id = %s",
            (identity_id,),
        ).fetchone() == (1,)

        # 2. The same email (other case) for another invitation: 409, nothing created.
        second_token = await invitation("inv-b")
        other_phone = phone_handle()
        taken = await api.post(
            ENROLL,
            json={
                "invitation_token": second_token,
                "login_handle": other_phone,
                "password": PASSWORD,
                "login_email": "Dra.Perez@CLINICA.example",
            },
        )
        assert taken.status_code == 409 and _code(taken) == "login_email_unavailable"
        assert _identity_by_handle(conn, other_phone) is None
        pending = conn.execute(
            "SELECT status, native_identity_id FROM request_engine.account_invitations"
            " WHERE token_digest = sha256(convert_to(%s, 'UTF8'))",
            (second_token,),
        ).fetchone()
        assert pending == ("pending", None)
        assert conn.execute(
            "SELECT count(*) FROM request_engine.account_entitlements"
            " WHERE identity_authority_id = %s",
            (authority_id,),
        ).fetchone() == (1,)
        # An email that is somebody's login handle is taken too (the root's handle).
        as_handle = await api.post(
            ENROLL,
            json={
                "invitation_token": second_token,
                "login_handle": other_phone,
                "password": PASSWORD,
                "login_email": "root@example.test",
            },
        )
        assert as_handle.status_code == 409 and _code(as_handle) == "login_email_unavailable"

        # 3. Invalid emails: 422 before anything is written.
        for bad in (
            "",
            "sin-arroba",
            "a@b@c.example",
            "@clinica.example",
            "dra@",
            "dra@local",
            "dra perez@clinica.example",
            "dra@clin\u0000ica.example",
            "x" * 250 + "@a.do",
        ):
            invalid = await api.post(
                ENROLL,
                json={
                    "invitation_token": second_token,
                    "login_handle": other_phone,
                    "password": PASSWORD,
                    "login_email": bad,
                },
            )
            assert invalid.status_code == 422, (bad, invalid.text)
            assert _code(invalid) == "login_email_invalid"
        assert _identity_by_handle(conn, other_phone) is None

        # 4. The untouched invitation still works without an email; no alias, phone sign-in.
        plain = await api.post(
            ENROLL,
            json={
                "invitation_token": second_token,
                "login_handle": other_phone,
                "password": PASSWORD,
            },
        )
        assert plain.status_code == 201, plain.text
        assert plain.json()["login_email"] is None
        plain_login = await _sign_in(api, other_phone, PASSWORD)
        assert plain_login.status_code == 201
        plain_ready = await api.get(
            READINESS, headers=_bearer(str(plain_login.json()["access_token"]))
        )
        assert plain_ready.json()["login_email"] is None

        # 5. A new login handle equal to someone's login email is refused (never shadows it).
        shadow = await api.post(
            "/auth/native/identities",
            json={"login_handle": "dra.perez@clinica.example", "password": PASSWORD},
        )
        assert shadow.status_code == 409 and _code(shadow) == "native_identity_already_exists"
        assert _identity_by_handle(conn, "dra.perez@clinica.example") is None
        assert (await _sign_in(api, "dra.perez@clinica.example", PASSWORD)).status_code == 201

        # 6. A Platform Owner is never resolved by an alias (planted directly: backstop).
        root_id = _identity_by_handle(conn, "root@example.test")
        assert root_id is not None
        conn.execute(
            "INSERT INTO request_engine.native_login_emails (native_identity_id, login_email)"
            " VALUES (%s, 'dueno.plataforma@example.test')",
            (root_id,),
        )
        refused = await _sign_in(cp, "dueno.plataforma@example.test", ROOT_PASSWORD)
        assert refused.status_code == 401 and _code(refused) == "credential_invalid"
        assert (await _sign_in(cp, "root@example.test", ROOT_PASSWORD)).status_code == 201


@pytest.mark.asyncio
async def test_staff_enrollment_and_password_set_attach_the_email_atomically(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    authority_id = native_authority(conn)
    app = runtime_app(e2e_session_factory, authority_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://api.test") as api:
        # Staff password enrollment with an email: both names sign in.
        owner_phone = phone_handle()
        owner_email = f"dueno.{uuid4().hex[:8]}@clinica.example"
        enrolled = await api.post(
            "/auth/native/identities",
            json={
                "login_handle": owner_phone,
                "password": OWNER_PASSWORD,
                "login_email": owner_email.upper(),
            },
        )
        assert enrolled.status_code == 201, enrolled.text
        assert enrolled.json()["login_email"] == owner_email
        assert (await _sign_in(api, owner_email, OWNER_PASSWORD)).status_code == 201
        assert (await _sign_in(api, owner_phone, OWNER_PASSWORD)).status_code == 201
        # Duplicate email on the staff path: 409 and no identity.
        clash_phone = phone_handle()
        clash = await api.post(
            "/auth/native/identities",
            json={
                "login_handle": clash_phone,
                "password": OWNER_PASSWORD,
                "login_email": owner_email,
            },
        )
        assert clash.status_code == 409 and _code(clash) == "login_email_unavailable"
        assert _identity_by_handle(conn, clash_phone) is None
        bad = await api.post(
            "/auth/native/identities",
            json={
                "login_handle": clash_phone,
                "password": OWNER_PASSWORD,
                "login_email": "no es correo",
            },
        )
        assert bad.status_code == 422 and _code(bad) == "login_email_invalid"
        assert _identity_by_handle(conn, clash_phone) is None

        # Backstop: the definer never attaches an alias outside the creating transaction.
        owner_id = UUID(enrolled.json()["native_identity_id"])
        for source in ("identity_enrollment", "invitation_enrollment", "password_set"):
            probe = conn.execute(
                "SELECT request_auth.attach_native_login_email(%s, 'otro@clinica.example', %s)",
                (owner_id, source),
            ).fetchone()
            assert probe == ("invalid",)
        assert _alias_rows(conn, "otro@clinica.example") == []

        # A passkey-only employee adds email + password from a recent passkey session.
        organization_id, owner_token = await tenant_owner(api, conn, authority_id)
        employee_id, token = await passkey_only_employee(api, organization_id, owner_token)
        employee_email = f"recepcion.{uuid4().hex[:8]}@clinica.example"
        taken = await api.post(
            SET,
            headers=_bearer(token),
            json={"new_password": NEW_PASSWORD, "login_email": owner_email},
        )
        assert taken.status_code == 409 and _code(taken) == "login_email_unavailable"
        invalid = await api.post(
            SET,
            headers=_bearer(token),
            json={"new_password": NEW_PASSWORD, "login_email": "recepcion@"},
        )
        assert invalid.status_code == 422 and _code(invalid) == "login_email_invalid"
        # Neither left a password behind.
        assert password_rows(conn, employee_id) == []
        before = await api.get(READINESS, headers=_bearer(token))
        assert before.json()["has_password"] is False and before.json()["login_email"] is None

        created = await api.post(
            SET,
            headers=_bearer(token),
            json={"new_password": NEW_PASSWORD, "login_email": f" {employee_email} "},
        )
        assert created.status_code == 201, created.text
        assert created.json()["login_email"] == employee_email
        after = await api.get(READINESS, headers=_bearer(token))
        assert after.json()["has_password"] is True
        assert after.json()["login_email"] == employee_email
        assert (await _sign_in(api, employee_email, NEW_PASSWORD)).status_code == 201
        assert conn.execute(
            "SELECT source, session_id FROM request_engine.native_login_email_facts"
            " WHERE native_identity_id = %s",
            (employee_id,),
        ).fetchall() == [("password_set", UUID(token.split(".")[0]))]


@pytest.mark.concurrency
def test_two_simultaneous_claims_of_one_email_leave_one_winner(
    e2e_admin_conn: PgConnection,
) -> None:
    conn = e2e_admin_conn
    authority_id = native_authority(conn)
    email = f"carrera.{uuid4().hex[:8]}@clinica.example"
    verifier = hash_password(PASSWORD)
    results: list[str] = []
    loser_phone = phone_handle()

    def enroll(connection: PgConnection, phone: str) -> str:
        identity_id = uuid4()
        created = connection.execute(
            "SELECT request_auth.create_native_identity(%s, %s, %s, %s, %s)",
            (authority_id, identity_id, phone, uuid4(), verifier),
        ).fetchone()
        assert created == (True,)
        row = connection.execute(
            "SELECT request_auth.attach_native_login_email(%s, %s, 'identity_enrollment')",
            (identity_id, email),
        ).fetchone()
        assert row is not None
        return str(row[0])

    with independent_connection() as first, independent_connection() as second:
        first_pid = first.info.backend_pid
        assert enroll(first, phone_handle()) == "attached"  # uncommitted: holds the name

        def race() -> None:
            outcome = enroll(second, loser_phone)
            if outcome == "attached":
                second.commit()
            else:
                second.rollback()  # what the API does on anything but attached
            results.append(outcome)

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
            assert time.monotonic() < deadline, "the second claim never waited on the first"
            time.sleep(0.05)
        first.commit()
        loser.join(timeout=10)
    assert results == ["unavailable"]
    assert len(_alias_rows(conn, email)) == 1
    assert _identity_by_handle(conn, loser_phone) is None
