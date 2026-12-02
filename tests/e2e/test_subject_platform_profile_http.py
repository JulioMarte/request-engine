"""T2: the patient's own platform profile (S0d ``subject_channel_consent``) over HTTP on PG 18.

Protected guarantees: INV-SUBJECT-PROFILE-001 (new), the S0d obligations it reuses (keyed
fingerprints only, no source tenant revealed, consented fields only), INV-TENANT-001,
INV-AUTHORITY-001.

Plausible defects that must turn this red:

* data copied to a second clinic without the patient's own consent from their number, or
  by a person's session instead of the channel adapter;
* the global index holding the raw number, or the profile holding a phone, a clinic or
  anything beyond the consented name;
* any response naming or hinting the first clinic, or telling apart «never had a profile»,
  «revoked», «stale (recycled number)» and «already reused here»;
* the insurance (or any other local identifier) travelling with the reuse;
* a revocation that does not stop the next reuse, or a stale profile still offered;
* consent facts missing the date, the exact text, the clinic or the message id.

Execution boundary: the real application over ASGI with the least-privilege runtime role;
preconditions through HTTP where a public operation exists (registration from the
patient's own number), the passage of time through the admin connection.
"""

from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from request_engine.entrypoints.http.app import create_app
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext, PrincipalKind

from .operational_support import PgConnection
from .tenant_sandbox import SandboxResolver, TenantSandbox, seed_tenant_sandbox

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
    pytest.mark.adversarial,
    pytest.mark.security,
]

KEY = b"e2e-subject-profile-identity-key-32-bytes"
AGENT = frozenset(
    {
        "channels.attest_inbound_contact",
        "parties.register",
        "parties.lookup",
        "identity_exchange.subject_lookup",
        "identity_exchange.subject_consent",
    }
)
PATIENT, STRANGER = "+18095550771", "+18095550772"
QUESTION_A = (
    "Si quiere, guardo su nombre y teléfono en su perfil de la plataforma para que no tenga "
    "que repetirlos con otros negocios. ¿Lo guardo?"
)
QUESTION_B = (
    "¿Usamos los datos que ya tiene guardados en la plataforma (nombre y teléfono) para su "
    "cita con Clínica B?"
)


def _principal(conn: PgConnection, sandbox: TenantSandbox, kind: str) -> UUID:
    row = conn.execute(
        "INSERT INTO request_engine.principals (organization_id, principal_kind, "
        "external_subject) VALUES (%s, %s, %s) RETURNING id",
        (sandbox.organization_id, kind, f"t2-{kind}-{uuid4().hex}"),
    ).fetchone()
    assert row is not None
    return cast(UUID, row[0])


def _client(session_factory: SessionFactory, actors: dict[str, ActorContext]) -> AsyncClient:
    app = create_app(
        session_factory=session_factory,
        actor_resolver=SandboxResolver(actors),
        appointment_option_signing_key=b"request-engine-e2e-tenant-signing-key",
        identity_exchange_fingerprint_key=KEY,
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _h(token: str, sender: str | None, key: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if sender is not None:
        headers["X-RE-Inbound-Contact"] = f"whatsapp:{sender}"
    if key:
        headers["Idempotency-Key"] = uuid4().hex
    return headers


def _consent(text: str, message: str) -> dict[str, str]:
    return {"consent_text": text, "consent_message_id": message}


@pytest.mark.asyncio
async def test_patient_reuses_own_profile_at_another_clinic_only_with_own_consent(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    conn = e2e_admin_conn
    clinics = {name: seed_tenant_sandbox(conn, f"t2-{name}") for name in ("a", "b", "c")}
    actors: dict[str, ActorContext] = {}
    for name, sandbox in clinics.items():
        actors[f"agent-{name}"] = ActorContext(
            organization_id=sandbox.organization_id,
            principal_id=_principal(conn, sandbox, "agent"),
            capabilities=AGENT,
            principal_kind=PrincipalKind.AGENT,
        )
    actors["staff-b"] = ActorContext(
        organization_id=clinics["b"].organization_id,
        principal_id=_principal(conn, clinics["b"], "human"),
        capabilities=AGENT,
        principal_kind=PrincipalKind.HUMAN,
    )
    async with _client(e2e_session_factory, actors) as client:

        async def status(clinic: str, sender: str) -> dict[str, Any]:
            response = await client.get(
                "/v1/identity-exchange/subject-profile", headers=_h(f"agent-{clinic}", sender)
            )
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            return cast(dict[str, Any], response.json())

        async def adopt(clinic: str, sender: str) -> Any:
            return await client.post(
                "/v1/identity-exchange/subject-profile/adoptions",
                json=_consent(QUESTION_B, f"wamid.{uuid4().hex}"),
                headers=_h(f"agent-{clinic}", sender, key=True),
            )

        # Clinic A: the patient registers from their own number, has insurance there.
        registered = await client.post(
            "/v1/parties",
            json={
                "display_name": "Rosa Almonte",
                "contact_points": [
                    {"channel": "whatsapp", "value": PATIENT, "listed_for_another": False}
                ],
            },
            headers=_h("agent-a", PATIENT, key=True),
        )
        assert registered.status_code == 201, registered.text
        party_a = UUID(registered.json()["party_id"])
        conn.execute(
            "INSERT INTO request_engine.party_administrative_identifiers (organization_id, "
            "party_id, kind, issuer, normalized_issuer, value, normalized_value, "
            "created_by_principal_id, source_kind) VALUES (%s, %s, 'insurance_member', "
            "'ARS Prueba', 'ARS PRUEBA', '123456', '123456', %s, 'operator')",
            (clinics["a"].organization_id, party_a, actors["agent-a"].principal_id),
        )
        assert await status("a", PATIENT) == {"reuse_available": False, "save_available": True}
        # Nothing exists anywhere before the patient says «sí».
        assert await status("b", PATIENT) == {"reuse_available": False, "save_available": False}

        saved = await client.post(
            "/v1/identity-exchange/subject-profile",
            json=_consent(QUESTION_A, "wamid.save-1"),
            headers=_h("agent-a", PATIENT, key=True),
        )
        assert saved.status_code == 201, saved.text
        assert saved.json() == {"status": "saved"}
        assert await status("a", PATIENT) == {"reuse_available": False, "save_available": False}

        # The global index is keyed (never the raw number); the profile holds only the name.
        identifiers = conn.execute(
            "SELECT i.fingerprint, s.display_name FROM request_engine.portable_party_identifiers i "
            "JOIN request_engine.portable_party_subject_profiles s USING (portable_party_id) "
            "WHERE i.kind = 'whatsapp'"
        ).fetchall()
        assert len(identifiers) == 1
        fingerprint, name = identifiers[0]
        assert name == "Rosa Almonte"
        assert PATIENT not in fingerprint and PATIENT.lstrip("+") not in fingerprint
        profile_columns = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'request_engine' "
                "AND table_name = 'portable_party_subject_profiles'"
            ).fetchall()
        }
        assert not profile_columns & {"organization_id", "publisher_organization_id", "phone"}

        # Clinic B: a stranger learns nothing; the patient's first message is offered reuse.
        assert await status("b", STRANGER) == {"reuse_available": False, "save_available": False}
        assert await status("b", PATIENT) == {"reuse_available": True, "save_available": False}
        nobody = await adopt("b", STRANGER)
        assert nobody.status_code == 409, nobody.text

        # A person's session cannot assert the patient's channel consent.
        human = await client.post(
            "/v1/identity-exchange/subject-profile/adoptions",
            json=_consent(QUESTION_B, "wamid.human"),
            headers=_h("staff-b", PATIENT, key=True),
        )
        assert human.status_code == 403, human.text
        assert human.json()["error"]["code"] == "identity_exchange_channel_adapter_required"

        reused = await adopt("b", PATIENT)
        assert reused.status_code == 201, reused.text
        body = reused.json()
        assert body["display_name"] == "Rosa Almonte"
        assert body["consented_fields"] == ["display_name", "phone"]
        assert str(clinics["a"].organization_id) not in reused.text
        assert str(party_a) not in reused.text
        party_b = UUID(body["party_id"])
        org_b = clinics["b"].organization_id
        # A normal local Party holding the patient's own number, without the insurance.
        assert conn.execute(
            "SELECT p.display_name, cp.possession_method, cp.listed_for_another "
            "FROM request_engine.parties p JOIN request_engine.party_contact_points cp "
            "ON cp.party_id = p.id WHERE p.id = %s",
            (party_b,),
        ).fetchone() == ("Rosa Almonte", "channel_attested", False)
        assert conn.execute(
            "SELECT count(*) FROM request_engine.party_administrative_identifiers "
            "WHERE party_id = %s",
            (party_b,),
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT proof_kind, consented_fields FROM request_engine.organization_party_bindings "
            "WHERE organization_id = %s AND party_id = %s",
            (org_b, party_b),
        ).fetchone() == ("subject_channel_consent", ["display_name", "phone"])
        consent = conn.execute(
            "SELECT kind, party_id, consent_text, consent_message_id, contact_value, "
            "consented_at IS NOT NULL FROM request_engine.subject_identity_consents "
            "WHERE organization_id = %s",
            (org_b,),
        ).fetchall()
        assert len(consent) == 1
        assert consent[0][:3] == ("profile_reuse", party_b, QUESTION_B)
        assert consent[0][3].startswith("wamid.") and consent[0][4:] == (PATIENT, True)
        # Clinic B's own records never name clinic A.
        org_a = str(clinics["a"].organization_id)
        audit_text = conn.execute(
            "SELECT coalesce(string_agg(details::text, ' '), '') FROM request_engine.audit_records "
            "WHERE organization_id = %s",
            (org_b,),
        ).fetchone()
        assert audit_text is not None and org_a not in audit_text[0]
        assert str(party_a) not in audit_text[0]

        # Asked once: once reused (or registered) here, nothing is offered again, and a
        # second «sí» answers exactly like a stranger's.
        assert await status("b", PATIENT) == {"reuse_available": False, "save_available": False}
        again = await adopt("b", PATIENT)
        assert (again.status_code, again.json()) == (nobody.status_code, nobody.json())

        # «No compartan mis datos» from clinic B stops every future reuse, silently.
        revoked = await client.post(
            "/v1/identity-exchange/subject-profile/revocations",
            json=_consent("no compartan mis datos", "wamid.revoke-1"),
            headers=_h("agent-b", PATIENT, key=True),
        )
        assert (revoked.status_code, revoked.json()) == (200, {"status": "accepted"})
        stranger_revoked = await client.post(
            "/v1/identity-exchange/subject-profile/revocations",
            json=_consent("no compartan mis datos", "wamid.revoke-2"),
            headers=_h("agent-b", STRANGER, key=True),
        )
        assert (stranger_revoked.status_code, stranger_revoked.json()) == (
            revoked.status_code,
            revoked.json(),
        )
        assert conn.execute(
            "SELECT display_name, revoked_at IS NOT NULL "
            "FROM request_engine.portable_party_subject_profiles"
        ).fetchall() == [(None, True)]
        assert await status("c", PATIENT) == {"reuse_available": False, "save_available": False}
        after_revoke = await adopt("c", PATIENT)
        assert (after_revoke.status_code, after_revoke.json()) == (
            nobody.status_code,
            nobody.json(),
        )
        assert nobody.json()["error"]["code"] == "platform_profile_unavailable"

        # Saving again (new consent at A) restores it; a profile silent for 181 days is a
        # possibly recycled number: never offered, same answer.
        resaved = await client.post(
            "/v1/identity-exchange/subject-profile",
            json=_consent(QUESTION_A, "wamid.save-2"),
            headers=_h("agent-a", PATIENT, key=True),
        )
        assert resaved.status_code == 201, resaved.text
        assert await status("c", PATIENT) == {"reuse_available": True, "save_available": False}
        conn.execute(
            "UPDATE request_engine.portable_party_subject_profiles "
            "SET last_attested_at = clock_timestamp() - interval '181 days'"
        )
        assert await status("c", PATIENT) == {"reuse_available": False, "save_available": False}
        stale = await adopt("c", PATIENT)
        assert (stale.status_code, stale.json()) == (nobody.status_code, nobody.json())
        assert conn.execute(
            "SELECT count(*) FROM request_engine.parties WHERE organization_id = %s",
            (clinics["c"].organization_id,),
        ).fetchone() == (1,)  # only the sandbox's own subject; nothing created

        # Clinic A recorded both consents with the exact text and message ids.
        assert conn.execute(
            "SELECT kind, consent_text, consent_message_id FROM "
            "request_engine.subject_identity_consents WHERE organization_id = %s "
            "ORDER BY created_at",
            (clinics["a"].organization_id,),
        ).fetchall() == [
            ("profile_save", QUESTION_A, "wamid.save-1"),
            ("profile_save", QUESTION_A, "wamid.save-2"),
        ]
