"""Patient data by chat (owner decision 2026-11-24) over HTTP on PostgreSQL 18.

The WhatsApp assistant (an AGENT Principal) records the cédula and the insurance
(aseguradora + afiliado) a patient types or photographs, and notes the patient dictates
for an appointment, forwarding the sender's number in ``X-RE-Inbound-Contact``. Protected
guarantee: INV-PATIENT-DATA-BY-CHAT-001 (with INV-CHANNEL-POSSESSION-001 and
INV-APPOINTMENT-NOTES-001).

Plausible defects that must turn this red:

* any sender writing a cédula, an insurance or a note on somebody else's record, or the
  header being ignored (the call then runs as the operator agent);
* the value recorded as ``operator`` instead of the patient's own (``subject``, ``chat``);
* a repeated message creating a second row/revision or failing, and a different value
  overwriting the stored one instead of a typed 409;
* a conflict telling the sender which other client holds that cédula or affiliate number;
* a representative, a parent writing for a child registered with her number, or the
  number that booked an appointment being refused; a parent still writing for a child
  who now holds a number of her own;
* ``parties.add_administrative_identifier`` staying unclassified, so the assistant cannot
  record insurance even under a staff member's delegation;
* the JCE check digit rejecting an old cédula instead of only warning.

Execution boundary: the real application over ASGI with the least-privilege runtime role
(and, for the delegation case, the native stack with a real v17 clinic, staff delegation
and agent policy). Preconditions use the admin connection; oracles are authoritative
``party_identity_documents``, ``party_administrative_identifiers``, ``reservation_notes``,
``party_identity_revisions`` and ``audit_records`` rows.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from request_engine.entrypoints.http.app import create_native_app
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext, PrincipalKind

from .agent_policy_support import provision_agent_policy
from .operational_support import PgConnection
from .staff_delegation_support import (
    AGENT_POLICY,
    StaffDelegationWorld,
    build_staff_delegation_world,
    delegation_id_for,
    headers,
    ikey,
    native_authority,
)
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
        "appointments.find_slots",
        "appointments.book",
        "appointments.read",
        "appointments.annotate",
        "channels.attest_inbound_contact",
        "parties.register",
        "parties.lookup",
        "parties.add_document",
        "parties.add_administrative_identifier",
        "parties.authorize_representative",
    }
)
STAFF = frozenset(
    {
        "parties.add_document",
        "parties.add_administrative_identifier",
    }
)
HOLDER, OTHER, MOTHER, STRANGER, ANA_OWN = (
    "+18095550711",
    "+18095550722",
    "+18095550733",
    "+18095550744",
    "+18095550755",
)
# JCE check digits worked by hand (Luhn, weights 1,2,1,2,... over the first 10 digits).
CEDULA_HOLDER = "00100759935"
CEDULA_OTHER = "40212345678"
CEDULA_ANA = "03104567890"
CEDULA_OLD_STYLE = "22300112230"  # check digit should be 6: stored, with a warning
DAY = datetime(2030, 1, 7, 13, 0, tzinfo=UTC)  # Monday 09:00 in Santo Domingo


class World:
    def __init__(self, conn: PgConnection, sandbox: TenantSandbox) -> None:
        self.conn = conn
        self.sandbox = sandbox
        self.agent_id = self._id(
            "INSERT INTO request_engine.principals (organization_id, principal_kind, "
            "external_subject) VALUES (%s, 'agent', %s) RETURNING id",
            (sandbox.organization_id, f"chat-agent-{uuid4().hex}"),
        )
        self.staff_id = self._id(
            "INSERT INTO request_engine.principals (organization_id, principal_kind, "
            "external_subject) VALUES (%s, 'human', %s) RETURNING id",
            (sandbox.organization_id, f"chat-staff-{uuid4().hex}"),
        )
        org = sandbox.organization_id
        self.actors = {
            "agent": ActorContext(org, self.agent_id, AGENT, principal_kind=PrincipalKind.AGENT),
            "staff": ActorContext(org, self.staff_id, STAFF, principal_kind=PrincipalKind.HUMAN),
            # Holds the commands but not the channel attestation permission.
            "plain-agent": ActorContext(
                org,
                self.agent_id,
                AGENT - {"channels.attest_inbound_contact"},
                principal_kind=PrincipalKind.AGENT,
            ),
        }

    def _id(self, sql: str, params: tuple[object, ...]) -> UUID:
        row = self.conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
        assert row is not None
        return cast(UUID, row[0])

    def party(self, name: str) -> UUID:
        return self._id(
            "INSERT INTO request_engine.parties (organization_id, party_kind, display_name, "
            "source_kind) VALUES (%s, 'person', %s, 'operator') RETURNING id",
            (self.sandbox.organization_id, name),
        )

    def possessed_contact(self, party_id: UUID, value: str) -> None:
        contact = self._id(
            "INSERT INTO request_engine.party_contact_points (organization_id, party_id, "
            "channel, normalized_value, verified, source_kind) "
            "VALUES (%s, %s, 'whatsapp', %s, true, 'operator') RETURNING id",
            (self.sandbox.organization_id, party_id, value),
        )
        self.conn.execute(
            "UPDATE request_engine.party_contact_points SET possession_verified_at = "
            "clock_timestamp(), possession_method = 'staff_attested', "
            "possession_verified_by_principal_id = %s, possession_provenance = 'cédula vista' "
            "WHERE id = %s",
            (self.staff_id, contact),
        )

    def documents(self, party_id: UUID) -> list[tuple[Any, ...]]:
        return [
            tuple(row)
            for row in self.conn.execute(
                "SELECT normalized_value, source_kind, platform "
                "FROM request_engine.party_identity_documents "
                "WHERE party_id = %s AND active ORDER BY created_at",
                (party_id,),
            ).fetchall()
        ]

    def insurance(self, party_id: UUID) -> list[tuple[Any, ...]]:
        return [
            tuple(row)
            for row in self.conn.execute(
                "SELECT normalized_issuer, normalized_value, source_kind, platform "
                "FROM request_engine.party_administrative_identifiers "
                "WHERE party_id = %s AND active ORDER BY created_at",
                (party_id,),
            ).fetchall()
        ]

    def revisions(self, party_id: UUID) -> int:
        row = self.conn.execute(
            "SELECT count(*) FROM request_engine.party_identity_revisions WHERE party_id = %s",
            (party_id,),
        ).fetchone()
        assert row is not None
        return int(row[0])

    def audit_modes(self, command: str, aggregate_id: UUID) -> list[Any]:
        key = "subject_authority" if command == "appointments.annotate" else None
        details = [
            cast(dict[str, Any], row[0])
            for row in self.conn.execute(
                "SELECT details FROM request_engine.audit_records "
                "WHERE command_name = %s AND aggregate_id = %s ORDER BY created_at",
                (command, aggregate_id),
            ).fetchall()
        ]
        if key is None:
            return [item.get("sender_authority") for item in details]
        return [cast(dict[str, Any], item.get(key) or {}).get("mode") for item in details]


def _h(token: str, contact: str | None) -> dict[str, str]:
    result = {"Authorization": f"Bearer {token}", "Idempotency-Key": uuid4().hex}
    if contact is not None:
        result["X-RE-Inbound-Contact"] = f"whatsapp:{contact}"
    return result


async def _cedula(
    client: AsyncClient, party: UUID, value: str, sender: str | None, token: str = "agent"
) -> Any:
    return await client.post(
        f"/v1/parties/{party}/documents",
        json={"kind": "cedula", "value": value},
        headers=_h(token, sender),
    )


async def _insurance(
    client: AsyncClient,
    party: UUID,
    issuer: str,
    value: str,
    sender: str | None,
    token: str = "agent",
) -> Any:
    return await client.post(
        f"/v1/parties/{party}/administrative-identifiers",
        json={"kind": "insurance_member", "issuer": issuer, "value": value},
        headers=_h(token, sender),
    )


async def _note(client: AsyncClient, reservation_id: str, body: str, sender: str | None) -> Any:
    return await client.post(
        f"/v1/appointments/{reservation_id}/notes",
        json={"body": body},
        headers=_h("agent", sender),
    )


async def _book(client: AsyncClient, sandbox: TenantSandbox, party: UUID, sender: str) -> str:
    slots = await client.get(
        "/v1/appointments/slots",
        params={
            "offering_version_id": str(sandbox.offering_version_id),
            "location_id": str(sandbox.location_id),
            "window_start": DAY.isoformat(),
            "window_end": (DAY + timedelta(hours=4)).isoformat(),
        },
        headers={"Authorization": "Bearer agent"},
    )
    assert slots.status_code == 200, slots.text
    assert slots.json(), "the sandbox offers slots that day"
    booked = await client.post(
        "/v1/appointments",
        json={"option_id": slots.json()[0]["option_id"], "subject_party_id": str(party)},
        headers=_h("agent", sender),
    )
    assert booked.status_code in (200, 201), booked.text
    return cast(str, booked.json()["id"])


def _error(response: Any) -> tuple[int, str, dict[str, Any]]:
    error = response.json()["error"]
    return response.status_code, error["code"], error.get("details") or {}


@pytest.mark.asyncio
async def test_the_patient_records_their_own_cedula_and_insurance_from_their_number(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "chat-own"))
    holder = world.party("Rosa Peña")
    world.possessed_contact(holder, HOLDER)
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        added = await _cedula(client, holder, "001-0075993-5", HOLDER)
        again = await _cedula(client, holder, CEDULA_HOLDER, HOLDER)
        other_value = await _cedula(client, holder, CEDULA_OTHER, HOLDER)
        revisions_after_cedula = world.revisions(holder)
        insured = await _insurance(client, holder, "ARS Humano", "12 345 678", HOLDER)
        insured_again = await _insurance(client, holder, "ars  humano", "12345678", HOLDER)
        other_member = await _insurance(client, holder, "ARS Humano", "99999", HOLDER)
        no_permission = await _cedula(client, holder, CEDULA_HOLDER, HOLDER, "plain-agent")

    assert added.status_code == 201, added.text
    assert added.json()["normalized_value"] == CEDULA_HOLDER
    assert added.json()["warnings"] == []
    # The same cédula again (a second photo): the stored document, no new revision.
    assert again.status_code == 201, again.text
    assert again.json()["document_id"] == added.json()["document_id"]
    assert revisions_after_cedula == 1
    # A different cédula never overwrites the stored one.
    assert _error(other_value)[:2] == (409, "party_document_conflict")
    assert _error(other_value)[2]["conflict"] == "party_has_other_document"
    assert world.documents(holder) == [(CEDULA_HOLDER, "subject", "chat")]
    assert world.audit_modes("parties.add_document", holder) == ["holder_contact"]

    assert insured.status_code == 201, insured.text
    assert insured_again.status_code == 201, insured_again.text
    assert insured_again.json()["identifier_id"] == insured.json()["identifier_id"]
    assert _error(other_member)[:2] == (409, "party_administrative_identifier_conflict")
    assert _error(other_member)[2]["conflict"] == "party_has_other_identifier"
    assert world.insurance(holder) == [("ARS HUMANO", "12345678", "subject", "chat")]
    assert world.audit_modes(
        "parties.add_administrative_identifier", UUID(insured.json()["identifier_id"])
    ) == ["holder_contact"]

    # The attestation needs its own permission; without it nothing is assumed.
    assert _error(no_permission)[:2] == (403, "capability_required")


@pytest.mark.asyncio
async def test_a_sender_never_writes_on_or_learns_about_another_record(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "chat-other"))
    holder = world.party("Rosa Peña")
    world.possessed_contact(holder, HOLDER)
    pedro = world.party("Pedro Martínez")
    world.possessed_contact(pedro, OTHER)
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        assert (await _cedula(client, holder, CEDULA_HOLDER, HOLDER)).status_code == 201
        assert (await _insurance(client, holder, "ARS Humano", "123", HOLDER)).status_code == 201
        foreign_cedula = await _cedula(client, holder, CEDULA_OTHER, OTHER)
        foreign_insurance = await _insurance(client, holder, "ARS Palic", "555", OTHER)
        unknown_number = await _cedula(client, holder, CEDULA_OTHER, STRANGER)
        # Pedro types Rosa's numbers as his own.
        taken_cedula = await _cedula(client, pedro, CEDULA_HOLDER, OTHER)
        taken_insurance = await _insurance(client, pedro, "ARS Humano", "123", OTHER)
        old_style = await _cedula(client, pedro, CEDULA_OLD_STYLE, OTHER)
        # Staff (no attestation) keep the operator behaviour, including what they see.
        staff_conflict = await _cedula(client, pedro, CEDULA_HOLDER, None, "staff")
        staff_insurance = await _insurance(client, pedro, "ARS Universal", "777", None, "staff")

    for refused in (foreign_cedula, foreign_insurance, unknown_number):
        assert _error(refused)[:2] == (403, "holder_contact_required"), refused.text
    assert world.documents(holder) == [(CEDULA_HOLDER, "subject", "chat")]
    assert world.insurance(holder) == [("ARS HUMANO", "123", "subject", "chat")]

    status, code, details = _error(taken_cedula)
    assert (status, code, details["conflict"]) == (
        409,
        "party_document_conflict",
        "value_held_by_other_party",
    )
    assert "existing_party_id" not in details and "existing_display_name" not in details
    assert "Rosa" not in taken_cedula.text and str(holder) not in taken_cedula.text
    status, code, details = _error(taken_insurance)
    assert (status, code, details["conflict"]) == (
        409,
        "party_administrative_identifier_conflict",
        "value_held_by_other_party",
    )
    assert "existing_party_id" not in details and str(holder) not in taken_insurance.text

    # An old cédula failing the JCE check digit is stored, with a warning only.
    assert old_style.status_code == 201, old_style.text
    assert old_style.json()["warnings"] == ["cedula_check_digit_mismatch"]
    assert world.documents(pedro) == [(CEDULA_OLD_STYLE, "subject", "chat")]

    # Staff: unchanged operator path (409 names the other record; operator attribution).
    assert _error(staff_conflict)[:2] == (409, "party_document_conflict")
    assert _error(staff_conflict)[2]["existing_party_id"] == str(holder)
    assert staff_insurance.status_code == 201, staff_insurance.text
    assert ("ARS UNIVERSAL", "777", "operator", None) in world.insurance(pedro)


@pytest.mark.asyncio
async def test_representatives_and_a_parent_without_a_number_of_the_childs_own(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "chat-represent"))
    holder = world.party("Rosa Peña")
    world.possessed_contact(holder, HOLDER)
    world.possessed_contact(world.party("Juan Pérez"), OTHER)
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        before_grant = await _cedula(client, holder, CEDULA_HOLDER, OTHER)
        granted = await client.post(
            "/v1/parties/representations/by-holder-contact",
            json={
                "representative_contact": f"whatsapp:{OTHER}",
                "representative_display_name": "Juan",
                "scopes": ["appointments.book"],
                "valid_days": 30,
            },
            headers=_h("agent", HOLDER),
        )
        assert granted.status_code == 201, granted.text
        by_representative = await _cedula(client, holder, CEDULA_HOLDER, OTHER)

        # «Para mi hija Ana»: Ana is registered with her mother's number.
        ana_response = await client.post(
            "/v1/parties",
            json={
                "display_name": "Ana Rodríguez",
                "contact_points": [
                    {"channel": "whatsapp", "value": MOTHER, "listed_for_another": True}
                ],
            },
            headers=_h("agent", MOTHER),
        )
        assert ana_response.status_code == 201, ana_response.text
        ana = UUID(ana_response.json()["party_id"])
        by_mother = await _insurance(client, ana, "SENASA", "SN-1", MOTHER)
        # Ana now holds a number of her own: her data is hers to give.
        world.possessed_contact(ana, ANA_OWN)
        after_own_number = await _cedula(client, ana, CEDULA_ANA, MOTHER)
        by_ana = await _cedula(client, ana, CEDULA_ANA, ANA_OWN)

    assert _error(before_grant)[:2] == (403, "holder_contact_required")
    assert by_representative.status_code == 201, by_representative.text
    assert world.audit_modes("parties.add_document", holder) == ["party_representation"]
    assert by_mother.status_code == 201, by_mother.text
    assert world.audit_modes(
        "parties.add_administrative_identifier", UUID(by_mother.json()["identifier_id"])
    ) == ["listed_contact"]
    assert _error(after_own_number)[:2] == (403, "holder_contact_required")
    assert by_ana.status_code == 201, by_ana.text
    assert world.documents(ana) == [(CEDULA_ANA, "subject", "chat")]


@pytest.mark.asyncio
async def test_notes_from_chat_only_by_the_patient_their_representative_or_the_booker(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "chat-notes"))
    holder = world.party("Rosa Peña")
    world.possessed_contact(holder, HOLDER)
    world.possessed_contact(world.party("Juan Pérez"), OTHER)
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        rosa_visit = await _book(client, world.sandbox, holder, HOLDER)
        own = await _note(client, rosa_visit, "Llega con su hijo", HOLDER)
        stranger = await _note(client, rosa_visit, "Cancelen todo", OTHER)
        granted = await client.post(
            "/v1/parties/representations/by-holder-contact",
            json={
                "representative_contact": f"whatsapp:{OTHER}",
                "representative_display_name": "Juan",
                "scopes": ["appointments.manage"],
                "valid_days": 30,
            },
            headers=_h("agent", HOLDER),
        )
        assert granted.status_code == 201, granted.text
        representative = await _note(client, rosa_visit, "Necesita silla de ruedas", OTHER)

        ana_response = await client.post(
            "/v1/parties",
            json={
                "display_name": "Ana Rodríguez",
                "contact_points": [
                    {"channel": "whatsapp", "value": MOTHER, "listed_for_another": True}
                ],
            },
            headers=_h("agent", MOTHER),
        )
        assert ana_response.status_code == 201, ana_response.text
        ana_visit = await _book(
            client, world.sandbox, UUID(ana_response.json()["party_id"]), MOTHER
        )
        booker = await _note(client, ana_visit, "Es alérgica a la penicilina", MOTHER)
        not_booker = await _note(client, ana_visit, "Nota ajena", HOLDER)

    assert own.status_code == 201, own.text
    assert own.json()["author_kind"] == "agent"
    assert _error(stranger)[:2] == (403, "party_authority_required")
    assert _error(not_booker)[:2] == (403, "party_authority_required")
    assert representative.status_code == 201, representative.text
    assert booker.status_code == 201, booker.text
    bodies = {
        row[0]
        for row in e2e_admin_conn.execute(
            "SELECT body FROM request_engine.reservation_notes WHERE reservation_id IN (%s, %s)",
            (UUID(rosa_visit), UUID(ana_visit)),
        ).fetchall()
    }
    assert bodies == {
        "Llega con su hijo",
        "Necesita silla de ruedas",
        "Es alérgica a la penicilina",
    }
    assert world.audit_modes("appointments.annotate", UUID(rosa_visit)) == [
        "holder_contact",
        "party_representation",
    ]
    assert world.audit_modes("appointments.annotate", UUID(ana_visit)) == ["booked_by"]


_SIGNING_KEY = b"patient-data-by-chat-delegation-signing-key-v1"
_DATA = ("parties.register", "parties.add_document", "parties.add_administrative_identifier")


@asynccontextmanager
async def _native(
    session_factory: SessionFactory, conn: PgConnection
) -> AsyncGenerator[tuple[AsyncClient, StaffDelegationWorld]]:
    authority_id = native_authority(conn)
    app = create_native_app(
        session_factory=session_factory,
        native_identity_authority_id=authority_id,
        appointment_option_signing_key=_SIGNING_KEY,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        world = await build_staff_delegation_world(
            client, conn, session_factory, authority_id=authority_id
        )
        yield client, world


@pytest.mark.asyncio
async def test_the_assistant_records_insurance_under_the_owners_delegation(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """A real v17 clinic: the owner's delegation carries the identity-data commands and the
    owner-set agent policy allows them. Before this change the insurance command had no
    risk class, so the agent policy refused it under any delegation."""

    async with _native(e2e_session_factory, e2e_admin_conn) as (client, world):
        org, agent = world.organization_id, world.agent_token
        await provision_agent_policy(
            client,
            controller_headers=headers(world.owner_token, org),
            agent_principal_id=world.agent_id,
            allowed_capabilities=sorted(set(AGENT_POLICY) | set(_DATA)),
            risk_ceiling="external_commitment",
            max_mutations_per_minute=200,
        )
        delegation = await delegation_id_for(
            client, world, token=world.owner_token, capabilities=("authority.read_self", *_DATA)
        )
        patient = await client.post(
            "/v1/parties",
            headers=headers(agent, org, ikey("patient"), delegation_id=delegation),
            json={"display_name": "Luis Gómez"},
        )
        assert patient.status_code == 201, patient.text
        party = patient.json()["party_id"]
        without = await client.post(
            f"/v1/parties/{party}/administrative-identifiers",
            headers=headers(agent, org, ikey("ins-own")),
            json={"kind": "insurance_member", "issuer": "ARS Humano", "value": "4455"},
        )
        insurance = await client.post(
            f"/v1/parties/{party}/administrative-identifiers",
            headers=headers(agent, org, ikey("ins"), delegation_id=delegation),
            json={"kind": "insurance_member", "issuer": "ARS Humano", "value": "4455"},
        )
        cedula = await client.post(
            f"/v1/parties/{party}/documents",
            headers=headers(agent, org, ikey("doc"), delegation_id=delegation),
            json={"kind": "cedula", "value": CEDULA_OTHER},
        )

    assert _error(without)[:2] == (403, "capability_required")
    assert insurance.status_code == 201, insurance.text
    assert cedula.status_code == 201, cedula.text
    rows = e2e_admin_conn.execute(
        "SELECT source_kind FROM request_engine.party_administrative_identifiers "
        "WHERE party_id = %s",
        (UUID(party),),
    ).fetchall()
    assert [row[0] for row in rows] == ["operator"]
    audited = e2e_admin_conn.execute(
        "SELECT actor_principal_id, correlation_data->>'delegation_id' "
        "FROM request_engine.audit_records "
        "WHERE command_name = 'parties.add_administrative_identifier' AND aggregate_id = %s",
        (UUID(insurance.json()["identifier_id"]),),
    ).fetchall()
    assert audited == [(world.agent_id, str(delegation))]
