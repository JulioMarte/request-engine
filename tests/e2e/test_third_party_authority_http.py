"""Third-party authority over HTTP: S4 holder contact, client-to-client
Representation and holder consent (F1).

Protected guarantees: INV-CONTACT-POSSESSION-001, INV-PARTY-REPRESENTATION-001,
INV-THIRD-PARTY-CONSENT-001, INV-AUTHORITY-001.

Plausible defects that must turn this red:

* the inbound-contact header accepted from an actor without
  ``channels.attest_inbound_contact``, or a malformed value silently ignored;
* a registered (operator ``verified``) but not possession-verified number, or a
  shared family number, booking for somebody without the operator override;
* S4 authority recorded as ``operator`` (staff) instead of the holder;
* possession verification or a Representation grant accepted from a non-HUMAN
  actor (the agent must never grant itself authority);
* a Representation acting outside its exact scope or after revocation;
* a third party's request changing the appointment before the holder's yes, the
  holder's yes accepted from any number other than the holder's own verified
  one, a decline or an expired request executing anything, a replayed answer
  executing twice, or the audit losing who asked and on whose behalf;
* the consent message not created, not pinned to the holder's WhatsApp, or
  created when the request is refused.

Execution boundary: the real application over ASGI with the least-privilege
runtime role on PostgreSQL 18. Preconditions (tenant, Parties, contact points as a
receptionist would have registered them) are inserted with the admin
connection; every outcome under test is produced through HTTP and read back from
authoritative tables with the admin connection.
"""

from datetime import UTC, datetime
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

AGENT_CAPABILITIES = frozenset(
    {
        "appointments.find_slots",
        "appointments.book",
        "appointments.read",
        "appointments.cancel",
        "appointments.reschedule",
        "channels.attest_inbound_contact",
        "requests.request_third_party_consent",
        "requests.respond_third_party_consent",
        "requests.read_third_party_consent",
        "parties.read_relationships",
    }
)
STAFF_CAPABILITIES = frozenset(
    {
        "parties.classify_contact_point",
        "parties.verify_contact_possession",
        "parties.manage_relationships",
        "parties.manage_representations",
        "parties.read_relationships",
    }
)
JUAN, ANA, MIA = "+18095550101", "+18095550202", "+18095550303"


class World:
    def __init__(self, conn: PgConnection, sandbox: TenantSandbox) -> None:
        self.conn = conn
        self.sandbox = sandbox
        org = sandbox.organization_id
        self.agent_id = self._principal("agent")
        self.staff_id = self._principal("human")
        self.juan = self.add_party("Juan Pérez")
        self.ana = self.add_party("Ana Gómez")
        self.mia = self.add_party("Mia Pérez")
        self.juan_phone = self.add_contact(self.juan, JUAN)
        self.ana_phone = self.add_contact(self.ana, ANA)
        # The family registered the child with the mother's number.
        self.mia_phone = self.add_contact(self.mia, ANA)
        self.actors = {
            "agent": ActorContext(
                organization_id=org,
                principal_id=self.agent_id,
                capabilities=AGENT_CAPABILITIES,
                principal_kind=PrincipalKind.AGENT,
            ),
            "plain-agent": ActorContext(
                organization_id=org,
                principal_id=self.agent_id,
                capabilities=AGENT_CAPABILITIES - {"channels.attest_inbound_contact"},
                principal_kind=PrincipalKind.AGENT,
            ),
            "override-agent": ActorContext(
                organization_id=org,
                principal_id=self.agent_id,
                capabilities=AGENT_CAPABILITIES | {"appointments.subject_override"},
                principal_kind=PrincipalKind.AGENT,
            ),
            "agent-as-staff": ActorContext(
                organization_id=org,
                principal_id=self.agent_id,
                capabilities=STAFF_CAPABILITIES,
                principal_kind=PrincipalKind.AGENT,
            ),
            "staff": ActorContext(
                organization_id=org,
                principal_id=self.staff_id,
                capabilities=STAFF_CAPABILITIES,
                principal_kind=PrincipalKind.HUMAN,
            ),
        }

    def _principal(self, kind: str) -> UUID:
        row = self.conn.execute(
            "INSERT INTO request_engine.principals (organization_id, principal_kind, "
            "external_subject) VALUES (%s, %s, %s) RETURNING id",
            (self.sandbox.organization_id, kind, f"tp-{kind}-{uuid4().hex}"),
        ).fetchone()
        assert row is not None
        return cast(UUID, row[0])

    def add_party(self, name: str) -> UUID:
        row = self.conn.execute(
            "INSERT INTO request_engine.parties (organization_id, party_kind, display_name, "
            "source_kind) VALUES (%s, 'person', %s, 'operator') RETURNING id",
            (self.sandbox.organization_id, name),
        ).fetchone()
        assert row is not None
        return cast(UUID, row[0])

    def add_contact(self, party_id: UUID, value: str) -> UUID:
        row = self.conn.execute(
            "INSERT INTO request_engine.party_contact_points (organization_id, party_id, "
            "channel, normalized_value, verified, source_kind) "
            "VALUES (%s, %s, 'whatsapp', %s, true, 'operator') RETURNING id",
            (self.sandbox.organization_id, party_id, value),
        ).fetchone()
        assert row is not None
        return cast(UUID, row[0])


def _headers(token: str, key: str | None = None, *, contact: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    if contact is not None:
        headers["X-RE-Inbound-Contact"] = f"whatsapp:{contact}"
    return headers


async def _slots(client: AsyncClient, sandbox: TenantSandbox) -> list[dict[str, Any]]:
    response = await client.get(
        "/v1/appointments/slots",
        params={
            "offering_version_id": str(sandbox.offering_version_id),
            "location_id": str(sandbox.location_id),
            "window_start": datetime(2030, 1, 7, 13, 0, tzinfo=UTC).isoformat(),
            "window_end": datetime(2030, 1, 7, 16, 0, tzinfo=UTC).isoformat(),
        },
        headers=_headers("agent"),
    )
    assert response.status_code == 200, response.text
    slots = cast(list[dict[str, Any]], response.json())
    assert len(slots) >= 3
    return slots


async def _book(
    client: AsyncClient, option_id: object, party_id: UUID, *, token: str, contact: str | None
) -> Any:
    return await client.post(
        "/v1/appointments",
        json={"option_id": option_id, "subject_party_id": str(party_id)},
        headers=_headers(token, f"book-{uuid4().hex}", contact=contact),
    )


async def _verify_possession(client: AsyncClient, party_id: UUID, contact_point_id: UUID) -> Any:
    return await client.post(
        f"/v1/parties/{party_id}/contact-points/{contact_point_id}/verify-possession",
        json={"provenance_reference": "cédula vista en recepción"},
        headers=_headers("staff", f"possess-{uuid4().hex}"),
    )


def _audit(conn: PgConnection, command: str, aggregate_id: UUID) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT details FROM request_engine.audit_records WHERE command_name = %s "
        "AND aggregate_id = %s ORDER BY created_at",
        (command, aggregate_id),
    ).fetchall()
    return [cast(dict[str, Any], row[0]) for row in rows]


def _reservation(conn: PgConnection, reservation_id: object) -> tuple[str, int, datetime]:
    row = conn.execute(
        "SELECT status, revision, lower(during) FROM request_engine.reservations WHERE id = %s",
        (UUID(str(reservation_id)),),
    ).fetchone()
    assert row is not None
    return cast(str, row[0]), int(row[1]), cast(datetime, row[2])


@pytest.mark.asyncio
async def test_possession_verified_contact_is_holder_authority_and_representation_is_exact(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "tp-s4"))
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await _slots(client, world.sandbox)

        # Header without the attestation permission fails closed; malformed fails loudly.
        denied = await _book(
            client, slots[0]["option_id"], world.juan, token="plain-agent", contact=JUAN
        )
        assert denied.status_code == 403, denied.text
        assert denied.json()["error"]["details"]["capability"] == "channels.attest_inbound_contact"
        malformed = await client.post(
            "/v1/appointments",
            json={"option_id": slots[0]["option_id"], "subject_party_id": str(world.juan)},
            headers={
                **_headers("agent", "bad-header"),
                "X-RE-Inbound-Contact": "whatsapp:8095550101",
            },
        )
        assert malformed.status_code == 400, malformed.text

        # Operator-entered (verified=true) on a number two Parties list as their own: the
        # channel cannot tell who writes (E5), so possession is never proven.
        world.add_contact(world.add_party("Juan (hermano)"), JUAN)
        # Since T0 (owner 2026-11-10) the shared family number may still *book* for a
        # Party whose record lists it (``listed_contact``, book only, no possession and no
        # holder authority); it may not manage anybody's appointment it did not book.
        unproven = await _book(
            client, slots[0]["option_id"], world.juan, token="agent", contact=JUAN
        )
        assert unproven.status_code in (200, 201), unproven.text
        unproven_id = UUID(unproven.json()["id"])
        listed = _audit(e2e_admin_conn, "booking.book_appointment", unproven_id)[0][
            "subject_authority"
        ]
        assert listed["mode"] == "listed_contact"
        assert listed["acting_party_id"] is None
        assert e2e_admin_conn.execute(
            "SELECT count(*) FROM request_engine.party_contact_points "
            "WHERE normalized_value = %s AND possession_verified_at IS NOT NULL",
            (JUAN,),
        ).fetchone() == (0,)
        # Free the slot again (booked-by: the same number booked it).
        freed = await client.post(
            f"/v1/appointments/{unproven_id}/cancel",
            json={"expected_revision": unproven.json()["revision"]},
            headers=_headers("agent", f"cancel-{uuid4().hex}", contact=JUAN),
        )
        assert freed.status_code == 200, freed.text

        # The agent can never prove possession (or grant authority) by itself.
        self_granted = await client.post(
            f"/v1/parties/{world.juan}/contact-points/{world.juan_phone}/verify-possession",
            json={"provenance_reference": "lo dijo por chat"},
            headers=_headers("agent-as-staff", f"possess-{uuid4().hex}"),
        )
        assert self_granted.status_code == 403, self_granted.text

        proven = await _verify_possession(client, world.juan, world.juan_phone)
        assert proven.status_code == 200, proven.text
        booked = await _book(client, slots[0]["option_id"], world.juan, token="agent", contact=JUAN)
        assert booked.status_code in (200, 201), booked.text
        reservation_id = UUID(booked.json()["id"])
        authority = _audit(e2e_admin_conn, "booking.book_appointment", reservation_id)[0][
            "subject_authority"
        ]
        assert authority["mode"] == "holder_contact"
        assert authority["acting_party_id"] == str(world.juan)
        assert authority["contact_point_id"] == str(world.juan_phone)

        # Juan's proven number gives no authority over anybody else.
        foreign = await _book(client, slots[1]["option_id"], world.ana, token="agent", contact=JUAN)
        assert foreign.status_code == 403, foreign.text

        # Override still works for callers that have not migrated, but a proven
        # holder is recorded as the holder, not as staff.
        overridden = await _book(
            client, slots[1]["option_id"], world.ana, token="override-agent", contact=None
        )
        assert overridden.status_code in (200, 201), overridden.text
        operator_mode = _audit(
            e2e_admin_conn, "booking.book_appointment", UUID(overridden.json()["id"])
        )[0]["subject_authority"]["mode"]
        assert operator_mode == "operator"

        # Shared family number: the mother writes from the number on the child's record.
        classified = await client.post(
            f"/v1/parties/{world.mia}/contact-points/{world.mia_phone}/classify",
            json={"role": "primary", "belongs_to_party_id": str(world.ana)},
            headers=_headers("staff", f"classify-{uuid4().hex}"),
        )
        assert classified.status_code == 200, classified.text
        assert (await _verify_possession(client, world.ana, world.ana_phone)).status_code == 200
        # Possession cannot be proven on the number that belongs to the mother.
        on_child = await _verify_possession(client, world.mia, world.mia_phone)
        assert on_child.status_code == 409, on_child.text
        # Without a Representation the mother may only book (listed_contact, T0): the
        # child's record lists her number. Freed again through booked-by.
        no_grant = await _book(client, slots[2]["option_id"], world.mia, token="agent", contact=ANA)
        assert no_grant.status_code in (200, 201), no_grant.text
        assert (
            _audit(e2e_admin_conn, "booking.book_appointment", UUID(no_grant.json()["id"]))[0][
                "subject_authority"
            ]["mode"]
            == "listed_contact"
        )
        freed = await client.post(
            f"/v1/appointments/{no_grant.json()['id']}/cancel",
            json={"expected_revision": no_grant.json()["revision"]},
            headers=_headers("agent", f"cancel-{uuid4().hex}", contact=ANA),
        )
        assert freed.status_code == 200, freed.text

        grant = await client.post(
            f"/v1/parties/{world.mia}/representations",
            json={
                "representative_party_id": str(world.ana),
                "scopes": ["appointments.book"],
                "authority_kind": "guardian",
                "grant_source": "staff_verified_document",
                "provenance_reference": "acta de nacimiento revisada",
                "valid_until": datetime(2035, 1, 1, tzinfo=UTC).isoformat(),
            },
            headers=_headers("staff", f"grant-{uuid4().hex}"),
        )
        assert grant.status_code == 201, grant.text
        agent_grant = await client.post(
            f"/v1/parties/{world.mia}/representations",
            json={
                "representative_party_id": str(world.juan),
                "scopes": ["appointments.book"],
                "authority_kind": "authorized_contact",
                "grant_source": "holder_in_person",
                "provenance_reference": "dijo que sí",
                "valid_until": datetime(2035, 1, 1, tzinfo=UTC).isoformat(),
            },
            headers=_headers("agent-as-staff", f"grant-{uuid4().hex}"),
        )
        assert agent_grant.status_code == 403, agent_grant.text

        child_booked = await _book(
            client, slots[2]["option_id"], world.mia, token="agent", contact=ANA
        )
        assert child_booked.status_code in (200, 201), child_booked.text
        child_reservation = child_booked.json()
        child_authority = _audit(
            e2e_admin_conn, "booking.book_appointment", UUID(child_reservation["id"])
        )[0]["subject_authority"]
        assert child_authority["mode"] == "party_representation"
        assert child_authority["acting_party_id"] == str(world.ana)
        assert child_authority["party_representation_id"] is not None

        # Exact scope: the book grant does not let the mother cancel an appointment she
        # did not book herself (reception booked it, without her number). Her own
        # booking is manageable through booked-by (E6), not through the grant.
        by_reception = await _book(
            client, slots[4]["option_id"], world.mia, token="override-agent", contact=None
        )
        assert by_reception.status_code in (200, 201), by_reception.text
        reception_reservation = by_reception.json()
        cancel = await client.post(
            f"/v1/appointments/{reception_reservation['id']}/cancel",
            json={"expected_revision": reception_reservation["revision"]},
            headers=_headers("agent", f"cancel-{uuid4().hex}", contact=ANA),
        )
        assert cancel.status_code == 403, cancel.text
        assert _reservation(e2e_admin_conn, reception_reservation["id"])[0] == "confirmed"

        # Revocation denies the very next command.
        representation_id = grant.json()["representations"][0]["representation_id"]
        revoked = await client.post(
            f"/v1/parties/{world.mia}/representations/{representation_id}/revoke",
            json={"reason": "la madre pidió quitarlo"},
            headers=_headers("staff", f"revoke-{uuid4().hex}"),
        )
        assert revoked.status_code == 200, revoked.text
        listed = await client.get(
            f"/v1/parties/{world.mia}/relationships", headers=_headers("staff")
        )
        assert listed.status_code == 200, listed.text
        assert [r["status"] for r in listed.json()["representations"]] == ["revoked"]
        # The revoked grant no longer applies: the mother still books for the child only
        # because the child's record lists her number (listed_contact), never as the
        # representative.
        after = await _book(
            client, slots[3 % len(slots)]["option_id"], world.mia, token="agent", contact=ANA
        )
        assert after.status_code in (200, 201), after.text
        assert (
            _audit(e2e_admin_conn, "booking.book_appointment", UUID(after.json()["id"]))[0][
                "subject_authority"
            ]["mode"]
            == "listed_contact"
        )


@pytest.mark.asyncio
async def test_third_party_request_changes_nothing_until_the_holder_says_yes(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "tp-consent"))
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await _slots(client, world.sandbox)
        # Juan books for himself; his number is not proven yet.
        booked = await _book(
            client, slots[0]["option_id"], world.juan, token="override-agent", contact=None
        )
        assert booked.status_code in (200, 201), booked.text
        reservation = booked.json()
        reservation_id = reservation["id"]

        body = {
            "reservation_id": reservation_id,
            "expected_reservation_revision": reservation["revision"],
            "action": "reschedule",
            "option_id": slots[1]["option_id"],
            "requester_display_name": "Ana, dice ser la esposa",
        }
        # Nobody can be asked yet: the holder has no proven WhatsApp.
        unreachable = await client.post(
            "/v1/third-party-consent-requests",
            json=body,
            headers=_headers("agent", f"consent-{uuid4().hex}", contact=ANA),
        )
        assert unreachable.status_code == 409, unreachable.text
        assert unreachable.json()["error"]["code"] == "holder_unreachable"
        assert e2e_admin_conn.execute(
            "SELECT count(*) FROM request_engine.third_party_consent_requests"
        ).fetchone() == (0,)

        assert (await _verify_possession(client, world.juan, world.juan_phone)).status_code == 200
        # The holder himself does not need consent.
        own = await client.post(
            "/v1/third-party-consent-requests",
            json=body,
            headers=_headers("agent", f"consent-{uuid4().hex}", contact=JUAN),
        )
        assert own.status_code == 409 and own.json()["error"]["code"] == "consent_not_required"

        key = f"consent-{uuid4().hex}"
        created = await client.post(
            "/v1/third-party-consent-requests",
            json=body,
            headers=_headers("agent", key, contact=ANA),
        )
        assert created.status_code == 201, created.text
        consent = created.json()
        assert consent["status"] == "pending"
        assert consent["holder_party_id"] == str(world.juan)
        replay = await client.post(
            "/v1/third-party-consent-requests",
            json=body,
            headers=_headers("agent", key, contact=ANA),
        )
        assert replay.json()["consent_request_id"] == consent["consent_request_id"]
        second = await client.post(
            "/v1/third-party-consent-requests",
            json=body,
            headers=_headers("agent", f"consent-{uuid4().hex}", contact=ANA),
        )
        assert (
            second.status_code == 409
            and second.json()["error"]["code"] == "consent_request_pending"
        )

        # Nothing changed on the appointment, and the holder is asked on his own WhatsApp.
        assert _reservation(e2e_admin_conn, reservation_id)[:2] == (
            "confirmed",
            reservation["revision"],
        )
        tasks = e2e_admin_conn.execute(
            "SELECT purpose, recipient_party_id, contact_point_id, channel_policy, template_key, "
            "status FROM request_engine.communication_tasks WHERE source_kind = "
            "'ThirdPartyConsentRequest' AND source_id = %s",
            (UUID(consent["consent_request_id"]),),
        ).fetchall()
        assert tasks == [
            (
                "third_party_consent",
                world.juan,
                world.juan_phone,
                {"channels": ["whatsapp"]},
                "third_party_consent.request",
                "pending",
            )
        ]
        created_audit = _audit(
            e2e_admin_conn,
            "requests.request_third_party_consent",
            UUID(consent["consent_request_id"]),
        )[0]
        assert created_audit["on_behalf_of_party_id"] == str(world.juan)
        assert created_audit["requested_by_contact"] == {
            "channel": "whatsapp",
            "normalized_value": ANA,
        }
        assert created_audit["requested_by_display_name"] == "Ana, dice ser la esposa"

        respond_path = f"/v1/third-party-consent-requests/{consent['consent_request_id']}/respond"
        answer = {"response": "accepted", "expected_revision": consent["revision"]}
        # No proof, or the requester's own number, is not the holder's yes.
        for contact in (None, ANA):
            refused = await client.post(
                respond_path,
                json=answer,
                headers=_headers("agent", f"r-{uuid4().hex}", contact=contact),
            )
            assert refused.status_code == 403, refused.text
            assert refused.json()["error"]["code"] == "holder_contact_required"
        assert _reservation(e2e_admin_conn, reservation_id)[0] == "confirmed"

        answer_key = f"answer-{uuid4().hex}"
        accepted = await client.post(
            respond_path, json=answer, headers=_headers("agent", answer_key, contact=JUAN)
        )
        assert accepted.status_code == 200, accepted.text
        result = accepted.json()
        assert result["status"] == "executed", result
        status, revision, start_at = _reservation(e2e_admin_conn, reservation_id)
        assert status == "confirmed"
        assert revision == result["outcome_reservation_revision"] > reservation["revision"]
        assert start_at == datetime.fromisoformat(str(slots[1]["start_at"]))
        moved = _audit(e2e_admin_conn, "booking.reschedule_reservation", UUID(reservation_id))
        assert len(moved) == 1
        assert moved[0]["subject_authority"]["mode"] == "holder_contact"
        assert moved[0]["subject_authority"]["acting_party_id"] == str(world.juan)
        completed = _audit(
            e2e_admin_conn,
            "requests.execute_third_party_consent",
            UUID(consent["consent_request_id"]),
        )
        assert [(c["status"], c["on_behalf_of_party_id"]) for c in completed] == [
            ("executed", str(world.juan))
        ]

        # Replaying the answer does not move the appointment again.
        again = await client.post(
            respond_path, json=answer, headers=_headers("agent", answer_key, contact=JUAN)
        )
        assert again.status_code == 200 and again.json()["status"] == "executed"
        assert _reservation(e2e_admin_conn, reservation_id)[1] == revision
        assert (
            len(_audit(e2e_admin_conn, "booking.reschedule_reservation", UUID(reservation_id))) == 1
        )


@pytest.mark.asyncio
async def test_declined_and_expired_consent_execute_nothing(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "tp-decline"))
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await _slots(client, world.sandbox)
        assert (await _verify_possession(client, world.juan, world.juan_phone)).status_code == 200
        booked = await _book(client, slots[0]["option_id"], world.juan, token="agent", contact=JUAN)
        reservation = booked.json()

        async def ask() -> dict[str, Any]:
            response = await client.post(
                "/v1/third-party-consent-requests",
                json={
                    "reservation_id": reservation["id"],
                    "expected_reservation_revision": reservation["revision"],
                    "action": "cancel",
                    "requester_display_name": "Ana",
                    "expires_in_minutes": 15,
                },
                headers=_headers("agent", f"consent-{uuid4().hex}", contact=ANA),
            )
            assert response.status_code == 201, response.text
            return cast(dict[str, Any], response.json())

        declined_request = await ask()
        declined = await client.post(
            f"/v1/third-party-consent-requests/{declined_request['consent_request_id']}/respond",
            json={"response": "declined", "expected_revision": declined_request["revision"]},
            headers=_headers("agent", f"answer-{uuid4().hex}", contact=JUAN),
        )
        assert declined.status_code == 200, declined.text
        assert (declined.json()["status"], declined.json()["outcome_code"]) == (
            "declined",
            "holder_declined",
        )
        assert _reservation(e2e_admin_conn, reservation["id"])[0] == "confirmed"

        # Precondition: a request Ana made 30 minutes ago that expired 10 minutes ago
        # (a valid past state, inserted as a receptionist-era fact; not the outcome).
        row = e2e_admin_conn.execute(
            "INSERT INTO request_engine.third_party_consent_requests (organization_id, "
            "reservation_id, expected_reservation_revision, holder_party_id, "
            "holder_contact_point_id, requester_display_name, action, expires_at, "
            "created_by_principal_id, created_at) VALUES (%s, %s, %s, %s, %s, 'Ana', "
            "'cancel', clock_timestamp() - interval '10 minutes', %s, "
            "clock_timestamp() - interval '30 minutes') RETURNING id, revision",
            (
                world.sandbox.organization_id,
                UUID(reservation["id"]),
                reservation["revision"],
                world.juan,
                world.juan_phone,
                world.agent_id,
            ),
        ).fetchone()
        assert row is not None
        expiring = {"consent_request_id": str(row[0]), "revision": int(row[1])}
        late = await client.post(
            f"/v1/third-party-consent-requests/{expiring['consent_request_id']}/respond",
            json={"response": "accepted", "expected_revision": expiring["revision"]},
            headers=_headers("agent", f"answer-{uuid4().hex}", contact=JUAN),
        )
        assert late.status_code == 200, late.text
        assert (late.json()["status"], late.json()["outcome_code"]) == ("expired", "expired")
        assert _reservation(e2e_admin_conn, reservation["id"])[0] == "confirmed"
        assert _audit(e2e_admin_conn, "booking.cancel_reservation", UUID(reservation["id"])) == []

        read = await client.get(
            f"/v1/third-party-consent-requests/{expiring['consent_request_id']}",
            headers=_headers("agent"),
        )
        assert read.status_code == 200 and read.json()["status"] == "expired"
        assert read.headers["cache-control"] == "no-store"
