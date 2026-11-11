"""Changes asked by another person (T0+T1, owner decisions 2026-11-10) over HTTP on PG 18.

Protected guarantees: INV-PARTY-REPRESENTATION-001 (holder_channel source, 90 days,
guardian of a minor until 18), INV-RESERVATION-BOOKED-BY-001 (the patient decides),
INV-THIRD-PARTY-CONSENT-001 (expiry at min(24 h, start), staff follow-up),
INV-AUTHORITY-001.

Plausible defects that must turn this red:

* the patient agent still needing (or being able to use) the operator override to book
  for a family member, or the new book-only ``listed_contact`` rule reaching a cancel,
  another number, or a Party that does not list the sender's number;
* whoever booked still managing the appointment of a patient who holds a number of
  their own (an adult son, a teenager), or seeing it in E1/E2;
* a holder authorization accepted from a number that is not the holder's own, lasting
  more than 90 days, surviving revocation, revocable by somebody else, or reaching a
  clinic-registered guardian; staff able to forge a ``holder_channel`` grant;
* a guardianship of a minor not ending on the 18th birthday, granted for an adult, or
  granted by an AGENT;
* a third-party request outliving the appointment start, an unanswered request not
  reaching staff, the patient agent listing them, or a review recorded twice.

Execution boundary: the real application over ASGI with the least-privilege runtime
role. Preconditions (tenant, Parties, contact points as reception registered them, and
the passage of time) use the admin connection; outcomes come through HTTP and are read
back from authoritative rows.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import psycopg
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

# The patient agent after T0: no appointments.subject_override.
AGENT = frozenset(
    {
        "appointments.find_slots",
        "appointments.book",
        "appointments.read",
        "appointments.read_own",
        "appointments.cancel",
        "appointments.reschedule",
        "channels.attest_inbound_contact",
        "parties.register",
        "parties.read_relationships",
        "parties.authorize_representative",
        "parties.read_own_representations",
        "requests.request_third_party_consent",
        "requests.respond_third_party_consent",
        "requests.read_third_party_consent",
        "requests.list_unanswered_third_party_consent",
        "requests.review_third_party_consent",
    }
)
STAFF = frozenset(
    {
        "appointments.find_slots",
        "appointments.book",
        "appointments.subject_override",
        "parties.manage_representations",
        "parties.read_relationships",
        "requests.list_unanswered_third_party_consent",
        "requests.review_third_party_consent",
    }
)
MARIA, PEDRO, SOFIA, ANA, STRANGER = (
    "+18095550111",
    "+18095550222",
    "+18095550333",
    "+18095550444",
    "+18095550999",
)
DAY = datetime(2030, 1, 7, 13, 0, tzinfo=UTC)  # Monday 09:00 in Santo Domingo


class World:
    def __init__(self, conn: PgConnection, sandbox: TenantSandbox) -> None:
        self.conn = conn
        self.sandbox = sandbox
        org = sandbox.organization_id
        self.agent_id = self._principal("agent")
        self.staff_id = self._principal("human")
        # María (mother), Pedro (adult son, own phone), Sofía (15, own phone),
        # Lucía (6, registered with the mother's number).
        self.maria = self.party("María Rodríguez")
        self.pedro = self.party("Pedro Rodríguez")
        self.sofia = self.party("Sofía Rodríguez")
        self.lucia = self.party("Lucía Rodríguez")
        self.maria_phone = self.contact(self.maria, MARIA)
        self.pedro_phone = self.contact(self.pedro, PEDRO)
        self.sofia_phone = self.contact(self.sofia, SOFIA)
        self.contact(self.sofia, MARIA)  # the mother's number also on the teen's record
        self.lucia_phone = self.contact(self.lucia, MARIA)

        def actor(capabilities: frozenset[str], kind: PrincipalKind, pid: UUID) -> ActorContext:
            return ActorContext(
                organization_id=org,
                principal_id=pid,
                capabilities=capabilities,
                principal_kind=kind,
            )

        self.actors = {
            "agent": actor(AGENT, PrincipalKind.AGENT, self.agent_id),
            "agent-as-staff": actor(STAFF, PrincipalKind.AGENT, self.agent_id),
            "staff": actor(STAFF, PrincipalKind.HUMAN, self.staff_id),
        }

    def _id(self, sql: str, params: tuple[object, ...]) -> UUID:
        row = self.conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
        assert row is not None
        return cast(UUID, row[0])

    def _principal(self, kind: str) -> UUID:
        return self._id(
            "INSERT INTO request_engine.principals (organization_id, principal_kind, "
            "external_subject) VALUES (%s, %s, %s) RETURNING id",
            (self.sandbox.organization_id, kind, f"t1-{kind}-{uuid4().hex}"),
        )

    def party(self, name: str) -> UUID:
        return self._id(
            "INSERT INTO request_engine.parties (organization_id, party_kind, display_name, "
            "source_kind) VALUES (%s, 'person', %s, 'operator') RETURNING id",
            (self.sandbox.organization_id, name),
        )

    def contact(self, party_id: UUID, value: str) -> UUID:
        return self._id(
            "INSERT INTO request_engine.party_contact_points (organization_id, party_id, "
            "channel, normalized_value, verified, source_kind) "
            "VALUES (%s, %s, 'whatsapp', %s, true, 'operator') RETURNING id",
            (self.sandbox.organization_id, party_id, value),
        )

    def staff_possession(self, contact_point_id: UUID) -> None:
        """Reception checked the ID: the number is this Party's own (precondition)."""

        self.conn.execute(
            "UPDATE request_engine.party_contact_points SET possession_verified_at = "
            "clock_timestamp(), possession_method = 'staff_attested', "
            "possession_verified_by_principal_id = %s, possession_provenance = 'cédula vista' "
            "WHERE id = %s",
            (self.staff_id, contact_point_id),
        )

    def reservation(self, reservation_id: object) -> tuple[Any, ...]:
        row = self.conn.execute(
            "SELECT status, booked_by_contact_value FROM request_engine.reservations WHERE id = %s",
            (UUID(str(reservation_id)),),
        ).fetchone()
        assert row is not None
        return tuple(row)


def _h(token: str, contact: str | None, key: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if contact is not None:
        headers["X-RE-Inbound-Contact"] = f"whatsapp:{contact}"
    if key:
        headers["Idempotency-Key"] = uuid4().hex
    return headers


def _mode(conn: PgConnection, command: str, aggregate_id: object) -> str:
    row = conn.execute(
        "SELECT details->'subject_authority'->>'mode' FROM request_engine.audit_records "
        "WHERE command_name = %s AND aggregate_id = %s ORDER BY created_at DESC LIMIT 1",
        (command, UUID(str(aggregate_id))),
    ).fetchone()
    assert row is not None
    return cast(str, row[0])


async def _slots(client: AsyncClient, sandbox: TenantSandbox) -> list[dict[str, Any]]:
    response = await client.get(
        "/v1/appointments/slots",
        params={
            "offering_version_id": str(sandbox.offering_version_id),
            "location_id": str(sandbox.location_id),
            "window_start": DAY.isoformat(),
            "window_end": (DAY + timedelta(hours=4)).isoformat(),
        },
        headers=_h("agent", None),
    )
    assert response.status_code == 200, response.text
    return cast(list[dict[str, Any]], response.json())


async def _book(
    client: AsyncClient, option: dict[str, Any], party: UUID, token: str, contact: str | None
) -> Any:
    return await client.post(
        "/v1/appointments",
        json={"option_id": option["option_id"], "subject_party_id": str(party)},
        headers=_h(token, contact, key=True),
    )


async def _cancel(client: AsyncClient, reservation: dict[str, Any], contact: str) -> Any:
    return await client.post(
        f"/v1/appointments/{reservation['id']}/cancel",
        json={"expected_revision": reservation["revision"]},
        headers=_h("agent", contact, key=True),
    )


async def _mine(client: AsyncClient, contact: str) -> list[str]:
    response = await client.get(
        "/v1/appointments/mine",
        params={
            "window_start": (DAY - timedelta(days=1)).isoformat(),
            "window_end": (DAY + timedelta(days=30)).isoformat(),
        },
        headers=_h("agent", contact),
    )
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()]


async def _ask_cancel(client: AsyncClient, holder: str, requester: str) -> Any:
    return await client.post(
        "/v1/third-party-consent-requests/by-holder-contact",
        json={
            "holder_contact": f"whatsapp:{holder}",
            "hint": {"local_date": "2030-01-07"},
            "action": "cancel",
            "requester_display_name": "María, dice ser la mamá",
        },
        headers=_h("agent", requester, key=True),
    )


@pytest.mark.asyncio
async def test_family_booking_without_override_and_the_patient_decides(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "t1-family"))
    world.staff_possession(world.maria_phone)
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await _slots(client, world.sandbox)

        # «Para mi hija Lucía»: the child's record lists the mother's number, so the agent
        # books without the override (book only) and the booking records who booked.
        lucia = await _book(client, slots[0], world.lucia, "agent", MARIA)
        assert lucia.status_code in (200, 201), lucia.text
        lucia_reservation = lucia.json()
        assert _mode(e2e_admin_conn, "booking.book_appointment", lucia_reservation["id"]) == (
            "listed_contact"
        )
        assert world.reservation(lucia_reservation["id"]) == ("confirmed", MARIA)
        # Another number, or a Party that does not list the sender, gets nothing.
        stranger = await _book(client, slots[1], world.lucia, "agent", STRANGER)
        assert stranger.status_code == 403, stranger.text
        not_listed = await _book(client, slots[1], world.pedro, "agent", MARIA)
        assert not_listed.status_code == 403, not_listed.text
        assert not_listed.json()["error"]["code"] == "party_authority_required"

        # listed_contact never manages: an appointment staff booked for the child is not
        # the mother's to cancel (no booked-by, no guardian registered).
        staff_booked = await _book(client, slots[2], world.lucia, "staff", None)
        assert staff_booked.status_code in (200, 201), staff_booked.text
        refused = await _cancel(client, staff_booked.json(), MARIA)
        assert refused.status_code == 403, refused.text
        # The child has no number of her own: who booked manages it (E6).
        cancelled = await _cancel(client, lucia_reservation, MARIA)
        assert cancelled.status_code == 200, cancelled.text
        assert _mode(e2e_admin_conn, "booking.cancel_reservation", lucia_reservation["id"]) == (
            "booked_by"
        )

        # Teenager with her own phone: the mother may book (her number is on the record)...
        sofia = await _book(client, slots[3], world.sofia, "agent", MARIA)
        assert sofia.status_code in (200, 201), sofia.text
        sofia_reservation = sofia.json()
        # ...and, while Sofía has not been reached on her own number, manage it.
        assert sofia_reservation["id"] in await _mine(client, MARIA)
        # Sofía writes from her own phone (books for herself): channel possession (E5).
        own = await _book(client, slots[4], world.sofia, "agent", SOFIA)
        assert own.status_code in (200, 201), own.text
        assert _mode(e2e_admin_conn, "booking.book_appointment", own.json()["id"]) == (
            "holder_contact"
        )
        # (She cancels that one herself, so the day has one appointment to ask about.)
        assert (await _cancel(client, own.json(), SOFIA)).status_code == 200
        # Now the patient decides: the mother neither sees nor cancels it through booked-by.
        assert sofia_reservation["id"] not in await _mine(client, MARIA)
        read = await client.get(
            f"/v1/appointments/{sofia_reservation['id']}", headers=_h("agent", MARIA)
        )
        assert read.status_code == 403, read.text
        mother_cancel = await _cancel(client, sofia_reservation, MARIA)
        assert mother_cancel.status_code == 403, mother_cancel.text
        assert world.reservation(sofia_reservation["id"])[0] == "confirmed"
        # The mother asks; the teenager confirms in her own chat; then it is cancelled.
        asked = await _ask_cancel(client, SOFIA, MARIA)
        assert (asked.status_code, asked.json()) == (202, {"status": "accepted"})
        pending = (
            await client.get("/v1/third-party-consent-requests/mine", headers=_h("agent", SOFIA))
        ).json()
        target = [
            p for p in pending if p["appointment"]["reservation_id"] == sofia_reservation["id"]
        ]
        assert len(target) == 1
        yes = await client.post(
            f"/v1/third-party-consent-requests/{target[0]['consent_request_id']}/respond",
            json={"response": "accepted", "expected_revision": target[0]["expected_revision"]},
            headers=_h("agent", SOFIA, key=True),
        )
        assert yes.status_code == 200, yes.text
        assert yes.json()["status"] == "executed"
        assert world.reservation(sofia_reservation["id"])[0] == "cancelled"


@pytest.mark.asyncio
async def test_holder_authorizes_and_revokes_from_their_own_number(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "t1-authorize"))
    world.staff_possession(world.pedro_phone)
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await _slots(client, world.sandbox)
        booked = await _book(client, slots[0], world.pedro, "agent", PEDRO)
        assert booked.status_code in (200, 201), booked.text
        pedro_reservation = booked.json()

        def grant(sender: str | None, **body: Any) -> Any:
            payload = {
                "representative_contact": f"whatsapp:{ANA}",
                "representative_display_name": "Ana Pérez",
                "scopes": ["appointments.book", "appointments.manage"],
                **body,
            }
            return client.post(
                "/v1/parties/representations/by-holder-contact",
                json=payload,
                headers=_h("agent", sender, key=True),
            )

        # Only the holder's own number authorizes; the header is mandatory.
        assert (await grant(None)).status_code == 400
        forged = await grant(STRANGER)
        assert forged.status_code == 403, forged.text
        assert forged.json()["error"]["code"] == "holder_contact_required"
        too_long = await grant(PEDRO, valid_days=91)
        assert too_long.status_code == 422, too_long.text
        self_grant = await grant(PEDRO, representative_contact=f"whatsapp:{PEDRO}")
        assert self_grant.status_code == 422, self_grant.text
        # Before the authorization Ana cannot touch Pedro's appointment.
        before = await _cancel(client, pedro_reservation, ANA)
        assert before.status_code == 403, before.text

        granted = await grant(PEDRO)
        assert granted.status_code == 201, granted.text
        body = granted.json()
        assert "representative_created" not in body  # review 2026-11-10, finding 3
        rows = body["representations"]
        assert sorted(r["scope_key"] for r in rows) == ["appointments.book", "appointments.manage"]
        for row in rows:
            assert row["grant_source"] == "holder_channel"
            assert row["authority_kind"] == "authorized_contact"
            assert row["represented_party_id"] == str(world.pedro)
            span = datetime.fromisoformat(row["valid_until"]) - datetime.fromisoformat(
                row["valid_from"]
            )
            # One instant for both bounds (review 2026-11-10, finding 5).
            assert span == timedelta(days=90)
        ana = UUID(body["representative_party_id"])
        assert e2e_admin_conn.execute(
            "SELECT display_name FROM request_engine.parties WHERE id = %s", (ana,)
        ).fetchone() == ("Ana Pérez",)
        again = await grant(PEDRO)
        assert again.status_code == 409, again.text
        assert again.json()["error"]["code"] == "party_representation_exists"

        mine = (
            await client.get("/v1/parties/representations/mine", headers=_h("agent", PEDRO))
        ).json()["items"]
        assert {(i["direction"], i["other_display_name"], i["scope_key"]) for i in mine} == {
            ("granted", "Ana Pérez", "appointments.book"),
            ("granted", "Ana Pérez", "appointments.manage"),
        }

        # Ana, writing from her own number, acts for Pedro directly (no consent round).
        ana_cancel = await _cancel(client, pedro_reservation, ANA)
        assert ana_cancel.status_code == 200, ana_cancel.text
        assert _mode(e2e_admin_conn, "booking.cancel_reservation", pedro_reservation["id"]) == (
            "party_representation"
        )
        received = (
            await client.get("/v1/parties/representations/mine", headers=_h("agent", ANA))
        ).json()["items"]
        assert {(i["direction"], i["other_display_name"]) for i in received} == {
            ("received", "Pedro Rodríguez")
        }

        # Somebody else cannot revoke it; the holder can, from the same number.
        manage_id = next(r["representation_id"] for r in rows if r["scope_key"].endswith("manage"))
        book_id = next(r["representation_id"] for r in rows if r["scope_key"].endswith("book"))
        foreign = await client.post(
            f"/v1/parties/representations/{manage_id}/revoke-by-holder-contact",
            json={},
            headers=_h("agent", ANA, key=True),
        )
        assert foreign.status_code == 404, foreign.text
        for representation_id in (manage_id, book_id):
            revoked = await client.post(
                f"/v1/parties/representations/{representation_id}/revoke-by-holder-contact",
                json={"reason": "ya no hace falta"},
                headers=_h("agent", PEDRO, key=True),
            )
            assert revoked.status_code == 200, revoked.text
            assert revoked.json()["status"] == "revoked"
        after = await _book(client, slots[1], world.pedro, "agent", ANA)
        assert after.status_code == 403, after.text
        assert (
            await client.get("/v1/parties/representations/mine", headers=_h("agent", PEDRO))
        ).json()["items"] == []

        # Staff cannot forge a holder grant, and the DB bounds it to 90 days.
        forged_source = await client.post(
            f"/v1/parties/{world.pedro}/representations",
            json={
                "representative_party_id": str(ana),
                "scopes": ["appointments.manage"],
                "authority_kind": "authorized_contact",
                "grant_source": "holder_channel",
                "provenance_reference": "probe",
                "valid_until": (datetime.now(UTC) + timedelta(days=10)).isoformat(),
            },
            headers=_h("staff", None, key=True),
        )
        assert forged_source.status_code == 422, forged_source.text
        with pytest.raises(psycopg.errors.CheckViolation):
            e2e_admin_conn.execute(
                "INSERT INTO request_engine.party_representations (organization_id, "
                "representative_party_id, represented_party_id, scope_key, authority_kind, "
                "grant_source, granted_by_principal_id, provenance_reference, valid_until) "
                "VALUES (%s, %s, %s, 'appointments.manage', 'authorized_contact', "
                "'holder_channel', %s, 'probe', clock_timestamp() + interval '91 days')",
                (world.sandbox.organization_id, ana, world.pedro, world.agent_id),
            )


@pytest.mark.asyncio
async def test_guardian_of_a_minor_until_eighteen_registered_by_staff(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "t1-guardian"))
    world.staff_possession(world.maria_phone)
    today = datetime.now(UTC).date()
    birth = date(today.year - 6, 2, 29) if today.year % 4 == 2 else date(today.year - 6, 5, 3)

    async def guardian(token: str, **body: Any) -> Any:
        payload = {
            "representative_party_id": str(world.maria),
            "scopes": ["appointments.book", "appointments.manage"],
            "authority_kind": "guardian",
            "grant_source": "staff_verified_document",
            "provenance_reference": "Acta de nacimiento y cédula de la madre vistas",
            **body,
        }
        return await client.post(
            f"/v1/parties/{world.lucia}/representations",
            json=payload,
            headers=_h(token, None, key=True),
        )

    async with client_with_actors(e2e_session_factory, world.actors) as client:
        assert (await guardian("agent-as-staff", minor_birth_date=birth.isoformat())).json()[
            "error"
        ]["code"] == "party_authority_staff_only"
        adult = await guardian("staff", minor_birth_date=date(today.year - 18, 1, 1).isoformat())
        assert adult.status_code == 422, adult.text
        both = await guardian(
            "staff",
            minor_birth_date=birth.isoformat(),
            valid_until=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        )
        assert both.status_code == 422, both.text
        not_guardian = await guardian(
            "staff", minor_birth_date=birth.isoformat(), authority_kind="authorized_contact"
        )
        assert not_guardian.status_code == 422, not_guardian.text
        neither = await guardian("staff")
        assert neither.status_code == 422, neither.text

        granted = await guardian("staff", minor_birth_date=birth.isoformat())
        assert granted.status_code == 201, granted.text
        eighteen = (
            date(birth.year + 18, 2, 28)
            if (birth.month, birth.day) == (2, 29)
            else birth.replace(year=birth.year + 18)
        )
        for row in granted.json()["representations"]:
            assert datetime.fromisoformat(row["valid_until"]) == datetime(
                eighteen.year, eighteen.month, eighteen.day, tzinfo=UTC
            )
        # The birth date itself is not stored anywhere on the Party.
        assert str(birth) not in str(
            e2e_admin_conn.execute(
                "SELECT to_jsonb(p) FROM request_engine.parties p WHERE id = %s", (world.lucia,)
            ).fetchone()
        )

        # The registered guardian manages an appointment staff booked, without consent.
        slots = await _slots(client, world.sandbox)
        staff_booked = await _book(client, slots[0], world.lucia, "staff", None)
        assert staff_booked.status_code in (200, 201), staff_booked.text
        cancelled = await _cancel(client, staff_booked.json(), MARIA)
        assert cancelled.status_code == 200, cancelled.text
        assert _mode(e2e_admin_conn, "booking.cancel_reservation", staff_booked.json()["id"]) == (
            "party_representation"
        )
        # The holder (the child, through any number) cannot revoke a guardian.
        guardian_id = granted.json()["representations"][0]["representation_id"]
        not_holders = await client.post(
            f"/v1/parties/representations/{guardian_id}/revoke-by-holder-contact",
            json={},
            headers=_h("agent", MARIA, key=True),
        )
        assert not_holders.status_code == 404, not_holders.text

        links = await client.get(
            f"/v1/parties/{world.lucia}/relationships", headers=_h("staff", None)
        )
        assert links.status_code == 200, links.text
        names = {
            (r["representative_display_name"], r["represented_display_name"])
            for r in links.json()["representations"]
        }
        assert names == {("María Rodríguez", "Lucía Rodríguez")}


def _open_every_day(world: World) -> None:
    """Precondition: the clinic also opens Tuesday-Sunday all day (near appointments)."""

    sandbox = world.sandbox
    assignment = world.conn.execute(
        "SELECT id FROM request_engine.resource_location_assignments "
        "WHERE organization_id = %s AND resource_id = %s",
        (sandbox.organization_id, sandbox.resource_id),
    ).fetchone()
    assert assignment is not None
    for weekday in range(1, 7):
        world.conn.execute(
            "INSERT INTO request_engine.location_operational_hours (organization_id, "
            "location_id, weekday, local_start, local_end) VALUES (%s, %s, %s, '00:00', '23:59')",
            (sandbox.organization_id, sandbox.location_id, weekday),
        )
        world.conn.execute(
            "INSERT INTO request_engine.resource_location_availability (organization_id, "
            "resource_location_assignment_id, weekday, local_start, local_end) "
            "VALUES (%s, %s, %s, '00:00', '23:59')",
            (sandbox.organization_id, assignment[0], weekday),
        )


def _aged_request(world: World, reservation: dict[str, Any]) -> UUID:
    """Precondition: a request María made two days ago that Pedro never answered."""

    return world._id(  # pyright: ignore[reportPrivateUsage]
        "INSERT INTO request_engine.third_party_consent_requests (organization_id, "
        "reservation_id, expected_reservation_revision, holder_party_id, "
        "holder_contact_point_id, requester_contact_channel, requester_contact_value, "
        "requester_display_name, action, action_parameters, expires_at, "
        "created_by_principal_id, created_at) VALUES (%s, %s, %s, %s, %s, 'whatsapp', %s, "
        "'María, dice ser la mamá', 'cancel', '{}'::jsonb, "
        "clock_timestamp() - interval '1 day', %s, clock_timestamp() - interval '2 days') "
        "RETURNING id",
        (
            world.sandbox.organization_id,
            UUID(reservation["id"]),
            reservation["revision"],
            world.pedro,
            world.pedro_phone,
            MARIA,
            world.agent_id,
        ),
    )


@pytest.mark.asyncio
async def test_unanswered_requests_expire_by_the_appointment_and_reach_staff(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "t1-expiry"))
    world.staff_possession(world.pedro_phone)
    _open_every_day(world)
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await _slots(client, world.sandbox)
        booked = await _book(client, slots[0], world.pedro, "agent", PEDRO)
        assert booked.status_code in (200, 201), booked.text
        reservation = booked.json()

        # A far appointment (2030): the request lasts the default 24 h.
        asked = await _ask_cancel(client, PEDRO, MARIA)
        assert asked.status_code == 202, asked.text
        row = e2e_admin_conn.execute(
            "SELECT expires_at - created_at FROM request_engine.third_party_consent_requests "
            "WHERE reservation_id = %s",
            (UUID(reservation["id"]),),
        ).fetchone()
        assert row is not None
        assert timedelta(hours=23, minutes=59) < row[0] <= timedelta(hours=24)
        # Live requests are not staff's yet.
        listed = await client.get(
            "/v1/third-party-consent-requests/unanswered", headers=_h("staff", None)
        )
        assert listed.status_code == 200, listed.text
        assert listed.json()["items"] == []

        # An appointment starting within the day: the request expires at its start.
        now = datetime.now(UTC)
        near = await client.get(
            "/v1/appointments/slots",
            params={
                "offering_version_id": str(world.sandbox.offering_version_id),
                "location_id": str(world.sandbox.location_id),
                "window_start": (now + timedelta(hours=2)).isoformat(),
                "window_end": (now + timedelta(hours=20)).isoformat(),
            },
            headers=_h("agent", None),
        )
        assert near.status_code == 200, near.text
        assert near.json(), "the clinic is open every day in this world"
        soon_booked = await _book(client, near.json()[0], world.pedro, "agent", PEDRO)
        assert soon_booked.status_code in (200, 201), soon_booked.text
        soon = await client.post(
            "/v1/third-party-consent-requests",
            json={
                "reservation_id": soon_booked.json()["id"],
                "expected_reservation_revision": soon_booked.json()["revision"],
                "action": "cancel",
                "requester_display_name": "María",
            },
            headers=_h("agent", MARIA, key=True),
        )
        assert soon.status_code == 201, soon.text
        expiry = e2e_admin_conn.execute(
            "SELECT c.expires_at = lower(r.during), c.expires_at - c.created_at "
            "FROM request_engine.third_party_consent_requests c "
            "JOIN request_engine.reservations r ON r.id = c.reservation_id WHERE c.id = %s",
            (UUID(soon.json()["consent_request_id"]),),
        ).fetchone()
        assert expiry is not None and expiry[0] is True and expiry[1] < timedelta(hours=21)
        # A pending, not yet due request is not reviewable.
        early = await client.post(
            f"/v1/third-party-consent-requests/{soon.json()['consent_request_id']}/staff-review",
            json={"expected_revision": soon.json()["revision"], "note": "probe"},
            headers=_h("staff", None, key=True),
        )
        assert early.status_code == 409, early.text
        assert early.json()["error"]["code"] == "consent_request_not_expired"
        # Database backstop: review columns only on an expired request.
        with pytest.raises(psycopg.errors.CheckViolation):
            e2e_admin_conn.execute(
                "UPDATE request_engine.third_party_consent_requests SET staff_reviewed_at = "
                "clock_timestamp(), staff_reviewed_by_principal_id = %s, staff_review_note = "
                "'probe', revision = revision + 1 WHERE id = %s",
                (world.staff_id, UUID(soon.json()["consent_request_id"])),
            )

        # Nobody answered an older request: it reaches staff, never the patient agent.
        second = await _book(client, slots[1], world.pedro, "agent", PEDRO)
        assert second.status_code in (200, 201), second.text
        consent_id = _aged_request(world, second.json())
        agent_list = await client.get(
            "/v1/third-party-consent-requests/unanswered", headers=_h("agent", None)
        )
        assert agent_list.status_code == 403, agent_list.text
        assert agent_list.json()["error"]["code"] == "consent_staff_only"
        items = (
            await client.get(
                "/v1/third-party-consent-requests/unanswered", headers=_h("staff", None)
            )
        ).json()["items"]
        assert [i["consent_request_id"] for i in items] == [str(consent_id)]
        item = items[0]
        assert item["status"] == "expired"
        assert item["requester_contact"] == f"whatsapp:{MARIA}"
        assert item["requester_display_name"] == "María, dice ser la mamá"
        assert item["holder_display_name"] == "Pedro Rodríguez"
        assert item["appointment"]["reservation_id"] == second.json()["id"]
        assert item["appointment"]["status"] == "confirmed"
        # Pedro's late yes changes nothing (the stored request expires).
        late = await client.post(
            f"/v1/third-party-consent-requests/{consent_id}/respond",
            json={"response": "accepted", "expected_revision": item["revision"]},
            headers=_h("agent", PEDRO, key=True),
        )
        assert late.status_code == 200, late.text
        assert late.json()["status"] == "expired"
        assert world.reservation(second.json()["id"])[0] == "confirmed"
        stored = e2e_admin_conn.execute(
            "SELECT status, revision FROM request_engine.third_party_consent_requests "
            "WHERE id = %s",
            (consent_id,),
        ).fetchone()
        assert stored is not None and stored[0] == "expired"
        still_listed = (
            await client.get(
                "/v1/third-party-consent-requests/unanswered", headers=_h("staff", None)
            )
        ).json()["items"]
        assert [i["revision"] for i in still_listed] == [stored[1]]

        async def review(expected: int, token: str = "staff") -> Any:
            return await client.post(
                f"/v1/third-party-consent-requests/{consent_id}/staff-review",
                json={"expected_revision": expected, "note": "Llamé a Pedro: mantiene la cita"},
                headers=_h(token, None, key=True),
            )

        assert (await review(stored[1], "agent")).status_code == 403
        stale = await review(stored[1] - 1)
        assert stale.status_code == 409, stale.text
        done = await review(stored[1])
        assert done.status_code == 200, done.text
        assert done.json()["staff_review_note"] == "Llamé a Pedro: mantiene la cita"
        assert done.json()["staff_reviewed_at"] is not None
        reviewed = e2e_admin_conn.execute(
            "SELECT status, staff_reviewed_by_principal_id FROM "
            "request_engine.third_party_consent_requests WHERE id = %s",
            (consent_id,),
        ).fetchone()
        assert reviewed == ("expired", world.staff_id)
        twice = await review(stored[1] + 1)
        assert twice.status_code == 409, twice.text
        assert twice.json()["error"]["code"] == "consent_request_not_expired"
        assert (
            await client.get(
                "/v1/third-party-consent-requests/unanswered", headers=_h("staff", None)
            )
        ).json()["items"] == []
        # The review never touched the appointment.
        assert world.reservation(second.json()["id"])[0] == "confirmed"
