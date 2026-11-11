"""T3: one-time secure link for cédula and insurance, over HTTP on PG 18.

Protected guarantee: INV-PARTY-INTAKE-LINK-001 (new), INV-TENANT-001, INV-AUTHORITY-001.

Plausible defects that must turn this red:

* a link issued for a number the sender does not hold, or without the attested sender;
* the raw token stored anywhere (only its SHA-256 may be), or reusable after one use, after
  a newer link, after its expiry or after 10 rejected submissions;
* a value written to another business, to the link row, or overwriting/claiming a value
  another record of the business already has (that must only mark ``needs_review``);
* responses that differ between «stored» and «needs review» (the form must not reveal that
  a cédula is already known), or that echo the token or a value;
* the submission attributed to staff instead of the patient (``source_kind = subject``).

Execution boundary: the real application over ASGI with the least-privilege runtime role;
the public form calls carry no Authorization header at all.
"""

import hashlib
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient

from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext, PrincipalKind

from .operational_support import PgConnection
from .tenant_sandbox import TenantSandbox, client_with_actors, seed_tenant_sandbox

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
    pytest.mark.adversarial,
    pytest.mark.security,
]

AGENT = frozenset(
    {
        "channels.attest_inbound_contact",
        "parties.register",
        "parties.lookup",
        "parties.issue_intake_link",
    }
)
PATIENT, SECOND, STRANGER = "+18095550881", "+18095550882", "+18095550883"
CEDULA, TAKEN = "40212345678", "00112345679"


def _principal(conn: PgConnection, sandbox: TenantSandbox, kind: str) -> UUID:
    row = conn.execute(
        "INSERT INTO request_engine.principals (organization_id, principal_kind, "
        "external_subject) VALUES (%s, %s, %s) RETURNING id",
        (sandbox.organization_id, kind, f"t3-{kind}-{uuid4().hex}"),
    ).fetchone()
    assert row is not None
    return cast(UUID, row[0])


def _h(sender: str | None, key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": "Bearer agent"}
    if sender is not None:
        headers["X-RE-Inbound-Contact"] = f"whatsapp:{sender}"
    headers["Idempotency-Key"] = key or uuid4().hex
    return headers


async def _register(client: AsyncClient, name: str, number: str) -> UUID:
    response = await client.post(
        "/v1/parties",
        json={
            "display_name": name,
            "contact_points": [
                {"channel": "whatsapp", "value": number, "listed_for_another": False}
            ],
        },
        headers=_h(number),
    )
    assert response.status_code == 201, response.text
    return UUID(response.json()["party_id"])


async def _issue(client: AsyncClient, sender: str, **extra: Any) -> Any:
    return await client.post(
        "/v1/party-intake-links",
        json={"fields": ["cedula", "insurance"], **extra},
        headers=_h(sender),
    )


async def _submit(client: AsyncClient, token: str, **values: Any) -> Any:
    return await client.post("/v1/party-intake-links:submit", json={"token": token, **values})


@pytest.mark.asyncio
async def test_one_time_link_writes_cedula_and_insurance_on_the_clinic_party_once(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    conn = e2e_admin_conn
    sandbox = seed_tenant_sandbox(conn, "t3-intake")
    other = seed_tenant_sandbox(conn, "t3-other")
    agent_id = _principal(conn, sandbox, "agent")
    actors = {
        "agent": ActorContext(
            organization_id=sandbox.organization_id,
            principal_id=agent_id,
            capabilities=AGENT,
            principal_kind=PrincipalKind.AGENT,
        ),
        "staff": ActorContext(
            organization_id=sandbox.organization_id,
            principal_id=_principal(conn, sandbox, "human"),
            capabilities=frozenset({"parties.lookup"}),
            principal_kind=PrincipalKind.HUMAN,
        ),
    }
    async with client_with_actors(e2e_session_factory, actors) as client:
        patient = await _register(client, "Paciente Formulario", PATIENT)

        no_header = await client.post(
            "/v1/party-intake-links",
            json={"fields": ["cedula"]},
            headers={"Authorization": "Bearer agent", "Idempotency-Key": uuid4().hex},
        )
        assert no_header.status_code == 400, no_header.text
        stranger = await _issue(client, STRANGER)
        assert stranger.status_code == 403, stranger.text
        assert stranger.json()["error"]["code"] == "holder_contact_required"

        key = uuid4().hex
        issued = await client.post(
            "/v1/party-intake-links",
            json={"fields": ["insurance", "cedula"]},
            headers=_h(PATIENT, key),
        )
        assert issued.status_code == 201, issued.text
        assert issued.headers["cache-control"] == "no-store"
        link = issued.json()
        token = cast(str, link["token"])
        assert link["fields"] == ["cedula", "insurance"]
        # Only the SHA-256 of the secret is stored; the token appears nowhere.
        secret = token.split(".", 1)[1]
        row = conn.execute(
            "SELECT token_hash, party_id, status, to_jsonb(l)::text "
            "FROM request_engine.party_intake_links l WHERE id = %s",
            (UUID(link["intake_link_id"]),),
        ).fetchone()
        assert row is not None
        assert row[0] == hashlib.sha256(secret.encode()).hexdigest()
        assert (row[1], row[2]) == (patient, "open")
        assert secret not in row[3]
        for table in ("idempotency_records", "audit_records"):
            dumped = conn.execute(
                f"SELECT coalesce(string_agg(to_jsonb(t)::text, ' '), '') "  # noqa: S608
                f"FROM request_engine.{table} t WHERE organization_id = %s",
                (sandbox.organization_id,),
            ).fetchone()
            assert dumped is not None and secret not in dumped[0]
        # A replayed key never re-reveals a token.
        replay = await client.post(
            "/v1/party-intake-links",
            json={"fields": ["insurance", "cedula"]},
            headers=_h(PATIENT, key),
        )
        assert replay.status_code == 201, replay.text
        assert replay.json()["token"] is None
        assert replay.json()["intake_link_id"] == link["intake_link_id"]

        # The public form: no Authorization header at all.
        form = await client.post("/v1/party-intake-links:read", json={"token": token})
        assert form.status_code == 200, form.text
        assert form.json()["business_display_name"] == sandbox.display_name
        assert form.json()["fields"] == ["cedula", "insurance"]
        assert token not in form.text

        bad = await _submit(client, token, cedula="123")
        assert bad.status_code == 422, bad.text
        assert bad.json()["error"]["details"] == {"field": "cedula"}
        assert "123" not in bad.text

        done = await _submit(
            client,
            token,
            cedula="402-1234567-8",
            insurance_issuer="ARS Prueba",
            insurance_member_id="AF 0099",
        )
        assert (done.status_code, done.json()) == (200, {"status": "received"})
        assert conn.execute(
            "SELECT normalized_value, source_kind, created_by_principal_id "
            "FROM request_engine.party_identity_documents WHERE party_id = %s AND kind = 'cedula'",
            (patient,),
        ).fetchone() == (CEDULA, "subject", agent_id)
        assert conn.execute(
            "SELECT issuer, normalized_value, source_kind FROM "
            "request_engine.party_administrative_identifiers WHERE party_id = %s",
            (patient,),
        ).fetchone() == ("ARS Prueba", "AF0099", "subject")
        assert conn.execute(
            "SELECT status, outcome, submitted_fields, review_reasons, failed_attempts "
            "FROM request_engine.party_intake_links WHERE id = %s",
            (UUID(link["intake_link_id"]),),
        ).fetchone() == ("submitted", "stored", ["cedula", "insurance"], None, 1)
        # Nothing reached the other business.
        assert conn.execute(
            "SELECT count(*) FROM request_engine.party_identity_documents "
            "WHERE organization_id = %s",
            (other.organization_id,),
        ).fetchone() == (0,)
        # Single use.
        reused = await _submit(client, token, cedula=CEDULA)
        assert reused.status_code == 404, reused.text
        assert reused.json()["error"]["code"] == "intake_link_invalid"
        assert (
            await client.post("/v1/party-intake-links:read", json={"token": token})
        ).status_code == 404
        # The values are not in the audit trail.
        audit = conn.execute(
            "SELECT coalesce(string_agg(details::text, ' '), '') FROM request_engine.audit_records "
            "WHERE organization_id = %s",
            (sandbox.organization_id,),
        ).fetchone()
        assert audit is not None and CEDULA not in audit[0] and "AF0099" not in audit[0]

        # Staff see what happened in the client card.
        listed = await client.get(
            f"/v1/parties/{patient}/intake-links", headers={"Authorization": "Bearer staff"}
        )
        assert listed.status_code == 200, listed.text
        assert [
            (i["status"], i["outcome"], i["submitted_fields"]) for i in listed.json()["items"]
        ] == [("submitted", "stored", ["cedula", "insurance"])]

        # A cédula another record of the business has: same answer, nothing written,
        # staff review it.
        second = await _register(client, "Segunda Persona", SECOND)
        holder_of_taken = await _register(client, "Dueño Cédula", STRANGER)
        conn.execute(
            "INSERT INTO request_engine.party_identity_documents (organization_id, party_id, "
            "kind, authority, normalized_value, created_by_principal_id, source_kind) "
            "VALUES (%s, %s, 'cedula', 'DO:JCE', %s, %s, 'operator')",
            (sandbox.organization_id, holder_of_taken, TAKEN, agent_id),
        )
        conflict_link = (await _issue(client, SECOND)).json()
        conflict = await _submit(
            client, conflict_link["token"], cedula=TAKEN, without_insurance=True
        )
        assert (conflict.status_code, conflict.json()) == (done.status_code, done.json())
        assert conn.execute(
            "SELECT outcome, review_reasons, submitted_fields "
            "FROM request_engine.party_intake_links WHERE id = %s",
            (UUID(conflict_link["intake_link_id"]),),
        ).fetchone() == ("needs_review", ["cedula_in_use"], ["cedula", "no_insurance"])
        assert conn.execute(
            "SELECT count(*) FROM request_engine.party_identity_documents WHERE party_id = %s",
            (second,),
        ).fetchone() == (0,)

        # A newer link supersedes the previous one.
        first = (await _issue(client, SECOND)).json()
        newer = (await _issue(client, SECOND)).json()
        assert (await _submit(client, first["token"], without_insurance=True)).status_code == 404
        # Ten rejected submissions lock the link.
        for _ in range(10):
            rejected = await _submit(client, newer["token"], cedula="1")
            assert rejected.status_code in (422, 404)
        locked = await _submit(client, newer["token"], without_insurance=True)
        assert locked.status_code == 404, locked.text
        assert conn.execute(
            "SELECT status, failed_attempts FROM request_engine.party_intake_links WHERE id = %s",
            (UUID(newer["intake_link_id"]),),
        ).fetchone() == ("locked", 10)

        # An expired link (precondition: issued two hours ago for one hour) opens nothing.
        expired_secret = "x" * 43
        conn.execute(
            "INSERT INTO request_engine.party_intake_links (organization_id, party_id, "
            "token_hash, fields, expires_at, issued_by_principal_id, created_at) VALUES "
            "(%s, %s, %s, ARRAY['cedula'], clock_timestamp() - interval '1 hour', %s, "
            "clock_timestamp() - interval '2 hours')",
            (
                sandbox.organization_id,
                patient,
                hashlib.sha256(expired_secret.encode()).hexdigest(),
                agent_id,
            ),
        )
        expired_token = f"{sandbox.organization_id.hex}.{expired_secret}"
        expired = await client.post("/v1/party-intake-links:read", json={"token": expired_token})
        assert expired.status_code == 404, expired.text
        # A token of this business presented with another business's id finds nothing.
        forged = f"{other.organization_id.hex}.{secret}"
        assert (
            await client.post("/v1/party-intake-links:read", json={"token": forged})
        ).status_code == 404
        garbage = await client.post("/v1/party-intake-links:read", json={"token": "z" * 60})
        assert garbage.status_code == 404, garbage.text
