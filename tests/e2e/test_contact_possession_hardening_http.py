"""Security review of T0+T1 (2026-11-10): own-number attestation hardening over HTTP on PG 18.

Protected guarantees: INV-CHANNEL-POSSESSION-001, INV-CONTACT-POSSESSION-001,
INV-RESERVATION-BOOKED-BY-001 (listed_contact), INV-PARTY-REPRESENTATION-001,
INV-AUTHORITY-001.

Plausible defects that must turn this red (each one existed before migration 0020):

* «para mi hija Ana» from an **unregistered** mother: the agent registers Ana with the
  mother's number, the number's single lister is Ana's record, and the next attested
  message makes the mother the possessor of Ana's record (holder authority over Ana:
  her appointments, cancelling what staff booked, authorizing others as Ana);
* a channel adapter registering the sender's own number without saying whose it is;
* reception registering a child with the parent's number and the parent's message
  attaching to the child's record although reception marked it «número de otra persona»;
* withdrawing a possession erasing the marker that kept a lost/recycled number from
  attaching to the next person who writes from it;
* the holder's list of authorizations showing the clinic's record of whoever holds the
  authorized number instead of the name the holder gave; ``representative_created`` or a
  distinct ``409 representative_ambiguous`` telling the holder the clinic knows a number;
* an authorization's ``valid_until`` not exactly ``valid_from + valid_days`` (the 90-day
  CHECK then failed by microseconds), and an expired authorization blocking a new one;
* the assistant renaming, or seeing the recorded name of, a Party the sender does not hold;
* the patient assistant reading a client's relationships list (documented staff-only).

Execution boundary: the real application over ASGI with the least-privilege runtime role.
Preconditions use the admin connection; outcomes come through HTTP and authoritative rows.
"""

from datetime import UTC, datetime, timedelta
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
        "appointments.find_slots",
        "appointments.book",
        "appointments.read",
        "appointments.read_own",
        "appointments.cancel",
        "channels.attest_inbound_contact",
        "parties.register",
        "parties.lookup",
        "parties.rename",
        "parties.read_relationships",
        "parties.authorize_representative",
        "parties.read_own_representations",
    }
)
STAFF = frozenset(
    {
        "appointments.find_slots",
        "appointments.book",
        "appointments.subject_override",
        "parties.register",
        "parties.verify_contact_possession",
        "parties.read_relationships",
    }
)
MOTHER, NEW_OWNER, HOLDER, OTHER, SHARED = (
    "+18095550611",
    "+18095550622",
    "+18095550633",
    "+18095550644",
    "+18095550655",
)
DAY = datetime(2030, 1, 7, 13, 0, tzinfo=UTC)  # Monday 09:00 in Santo Domingo


class World:
    def __init__(self, conn: PgConnection, sandbox: TenantSandbox) -> None:
        self.conn = conn
        self.sandbox = sandbox
        self.agent_id = self._principal("agent")
        self.staff_id = self._principal("human")

        def actor(capabilities: frozenset[str], kind: PrincipalKind, pid: UUID) -> ActorContext:
            return ActorContext(
                organization_id=sandbox.organization_id,
                principal_id=pid,
                capabilities=capabilities,
                principal_kind=kind,
            )

        self.actors = {
            "agent": actor(AGENT, PrincipalKind.AGENT, self.agent_id),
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
            (self.sandbox.organization_id, kind, f"sec-{kind}-{uuid4().hex}"),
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
        self.conn.execute(
            "UPDATE request_engine.party_contact_points SET possession_verified_at = "
            "clock_timestamp(), possession_method = 'staff_attested', "
            "possession_verified_by_principal_id = %s, possession_provenance = 'cédula vista' "
            "WHERE id = %s",
            (self.staff_id, contact_point_id),
        )

    def contacts_of(self, value: str) -> list[tuple[Any, ...]]:
        """(party display name, listed_for_another, possession method, blocked?) per row."""

        return [
            tuple(row)
            for row in self.conn.execute(
                "SELECT p.display_name, cp.listed_for_another, cp.possession_method, "
                "cp.possession_blocked_at IS NOT NULL "
                "FROM request_engine.party_contact_points cp JOIN request_engine.parties p "
                "ON p.id = cp.party_id WHERE cp.organization_id = %s "
                "AND cp.normalized_value = %s ORDER BY p.display_name",
                (self.sandbox.organization_id, value),
            ).fetchall()
        ]


def _h(token: str, contact: str | None, key: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if contact is not None:
        headers["X-RE-Inbound-Contact"] = f"whatsapp:{contact}"
    if key:
        headers["Idempotency-Key"] = uuid4().hex
    return headers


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


async def _register(
    client: AsyncClient, name: str, value: str, token: str, sender: str | None, **flag: Any
) -> Any:
    return await client.post(
        "/v1/parties",
        json={
            "display_name": name,
            "contact_points": [{"channel": "whatsapp", "value": value, **flag}],
        },
        headers=_h(token, sender, key=True),
    )


async def _mine(client: AsyncClient, sender: str, name: str | None = None) -> list[Any]:
    params = {"name": name} if name else {}
    response = await client.get("/v1/parties/mine", params=params, headers=_h("agent", sender))
    assert response.status_code == 200, response.text
    return cast(list[Any], response.json()["items"])


async def _grant(client: AsyncClient, holder: str, name: str, number: str) -> Any:
    return await client.post(
        "/v1/parties/representations/by-holder-contact",
        json={
            "representative_contact": f"whatsapp:{number}",
            "representative_display_name": name,
            "scopes": ["appointments.book"],
            "valid_days": 90,
        },
        headers=_h("agent", holder, key=True),
    )


@pytest.mark.asyncio
async def test_unregistered_mother_booking_for_her_daughter_never_holds_the_daughter(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "sec-mother"))
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await _slots(client, world.sandbox)
        # The channel adapter must say whose the sender's own number is.
        unsaid = await _register(client, "Ana Rodríguez", MOTHER, "agent", MOTHER)
        assert unsaid.status_code == 422, unsaid.text
        assert world.contacts_of(MOTHER) == []

        # «Para mi hija Ana», the mother has no record yet.
        ana_response = await _register(
            client, "Ana Rodríguez", MOTHER, "agent", MOTHER, listed_for_another=True
        )
        assert ana_response.status_code == 201, ana_response.text
        ana = UUID(ana_response.json()["party_id"])
        assert ana_response.json()["contact_points"][0]["listed_for_another"] is True
        booked = await _book(client, slots[0], ana, "agent", MOTHER)
        assert booked.status_code in (200, 201), booked.text
        # Later messages (attested commands) still never attach the number to Ana.
        assert world.contacts_of(MOTHER) == [("Ana Rodríguez", True, None, False)]

        # No holder authority over Ana: no E1 listing, no cancelling what staff booked,
        # no authorizing others as Ana, no renaming Ana.
        mine = await client.get(
            "/v1/appointments/mine",
            params={
                "window_start": (DAY - timedelta(days=1)).isoformat(),
                "window_end": (DAY + timedelta(days=30)).isoformat(),
            },
            headers=_h("agent", MOTHER),
        )
        assert mine.status_code == 200, mine.text
        staff_booked = await _book(client, slots[1], ana, "staff", None)
        assert staff_booked.status_code in (200, 201), staff_booked.text
        assert staff_booked.json()["id"] not in [item["id"] for item in mine.json()]
        refused = await client.post(
            f"/v1/appointments/{staff_booked.json()['id']}/cancel",
            json={"expected_revision": staff_booked.json()["revision"]},
            headers=_h("agent", MOTHER, key=True),
        )
        assert refused.status_code == 403, refused.text
        as_ana = await _grant(client, MOTHER, "Tía Rosa", OTHER)
        assert as_ana.status_code == 403, as_ana.text
        assert as_ana.json()["error"]["code"] == "holder_contact_required"
        renamed = await client.post(
            f"/v1/parties/{ana}/rename",
            json={"display_name": "Otra Persona"},
            headers=_h("agent", MOTHER, key=True),
        )
        assert renamed.status_code == 403, renamed.text
        assert renamed.json()["error"]["code"] == "holder_contact_required"

        # The sender sees Ana only by naming her (book only), never as herself.
        assert await _mine(client, MOTHER) == []
        named = await _mine(client, MOTHER, "ana rodriguez")
        assert [(i["relation"], i["display_name"]) for i in named] == [("listed", "Ana Rodríguez")]

        # The mother registers herself: her own record becomes the possessor.
        herself = await _register(
            client, "María Rodríguez", MOTHER, "agent", MOTHER, listed_for_another=False
        )
        assert herself.status_code == 201, herself.text
        assert world.contacts_of(MOTHER) == [
            ("Ana Rodríguez", True, None, False),
            ("María Rodríguez", False, "channel_attested", False),
        ]
        me = await _mine(client, MOTHER)
        assert [(i["relation"], i["display_name"]) for i in me] == [("holder", "María Rodríguez")]
        own_rename = await client.post(
            f"/v1/parties/{herself.json()['party_id']}/rename",
            json={"display_name": "María Rodríguez Peña"},
            headers=_h("agent", MOTHER, key=True),
        )
        assert own_rename.status_code == 200, own_rename.text


@pytest.mark.asyncio
async def test_reception_marks_a_parent_number_and_a_mistyped_one_stays_unrevealed(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "sec-staff"))
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await _slots(client, world.sandbox)
        # Reception registers a child with the father's number and says so.
        child = await _register(client, "Luis Gómez", OTHER, "staff", None, listed_for_another=True)
        assert child.status_code == 201, child.text
        father_books = await _book(client, slots[0], UUID(child.json()["party_id"]), "agent", OTHER)
        assert father_books.status_code in (200, 201), father_books.text
        assert world.contacts_of(OTHER) == [("Luis Gómez", True, None, False)]

        # Reception mistypes a patient's number (unmarked): the stranger who owns it is
        # not shown the patient's name before any proof (attestable, name withheld).
        await _register(client, "Paciente Desconocido", NEW_OWNER, "staff", None)
        seen = await _mine(client, NEW_OWNER)
        assert [(i["relation"], i["display_name"]) for i in seen] == [("attestable", None)]
        wrong_name = await _mine(client, NEW_OWNER, "Pedro Martínez")
        assert [i["name_matches"] for i in wrong_name] == [False]


@pytest.mark.asyncio
async def test_withdrawn_possession_blocks_the_number_until_staff_verify_again(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "sec-withdraw"))
    old = world.party("Dueña Anterior")
    old_phone = world.contact(old, NEW_OWNER)
    world.staff_possession(old_phone)
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await _slots(client, world.sandbox)
        withdrawn = await client.post(
            f"/v1/parties/{old}/contact-points/{old_phone}/withdraw-possession",
            json={"reason": "la paciente cambió de número"},
            headers=_h("staff", None, key=True),
        )
        assert withdrawn.status_code == 200, withdrawn.text
        assert world.contacts_of(NEW_OWNER) == [("Dueña Anterior", False, None, True)]

        # The new owner of the number writes and books: nothing attaches, nothing books
        # for the old record, and the value reveals nobody.
        attempt = await _book(client, slots[0], old, "agent", NEW_OWNER)
        assert attempt.status_code == 403, attempt.text
        assert world.contacts_of(NEW_OWNER) == [("Dueña Anterior", False, None, True)]
        assert await _mine(client, NEW_OWNER) == []
        newcomer = await _register(
            client, "Nuevo Dueño", NEW_OWNER, "agent", NEW_OWNER, listed_for_another=False
        )
        assert newcomer.status_code == 201, newcomer.text
        assert ("Nuevo Dueño", False, None, False) in world.contacts_of(NEW_OWNER)
        assert all(row[2] is None for row in world.contacts_of(NEW_OWNER))

        # Staff verify the newcomer's number: from then on it is theirs.
        new_cp = e2e_admin_conn.execute(
            "SELECT id FROM request_engine.party_contact_points WHERE party_id = %s",
            (UUID(newcomer.json()["party_id"]),),
        ).fetchone()
        assert new_cp is not None
        verified = await client.post(
            f"/v1/parties/{newcomer.json()['party_id']}/contact-points/{new_cp[0]}"
            "/verify-possession",
            json={"provenance_reference": "cédula vista en recepción"},
            headers=_h("staff", None, key=True),
        )
        assert verified.status_code == 200, verified.text
        own = await _book(client, slots[1], UUID(newcomer.json()["party_id"]), "agent", NEW_OWNER)
        assert own.status_code in (200, 201), own.text


@pytest.mark.asyncio
async def test_holder_authorizations_reveal_nothing_and_renew_after_expiry(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "sec-authorize"))
    holder = world.party("Titular Prueba")
    world.staff_possession(world.contact(holder, HOLDER))
    clinic_record = world.party("Pedro Martínez")  # the clinic's record of OTHER
    world.staff_possession(world.contact(clinic_record, OTHER))
    world.contact(world.party("Familia Uno"), SHARED)  # two Parties list SHARED, none holds
    world.contact(world.party("Familia Dos"), SHARED)
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        granted = await _grant(client, HOLDER, "Juan", OTHER)
        assert granted.status_code == 201, granted.text
        assert "representative_created" not in granted.json()
        row = granted.json()["representations"][0]
        span = datetime.fromisoformat(row["valid_until"]) - datetime.fromisoformat(
            row["valid_from"]
        )
        assert span == timedelta(days=90)
        listed = (
            await client.get("/v1/parties/representations/mine", headers=_h("agent", HOLDER))
        ).json()["items"]
        assert [i["other_display_name"] for i in listed] == ["Juan"]

        # A number several Parties list answers exactly like an unknown one.
        ambiguous = await _grant(client, HOLDER, "Vecina", SHARED)
        assert ambiguous.status_code == 201, ambiguous.text
        assert sorted(ambiguous.json()) == sorted(granted.json())

        # An authorization that ran out does not block a new one.
        e2e_admin_conn.execute(
            "INSERT INTO request_engine.party_representations (organization_id, "
            "representative_party_id, represented_party_id, scope_key, authority_kind, "
            "grant_source, granted_by_principal_id, provenance_reference, valid_from, "
            "valid_until) VALUES (%s, %s, %s, 'appointments.manage', 'authorized_contact', "
            "'holder_channel', %s, 'expired probe', clock_timestamp() - interval '30 days', "
            "clock_timestamp() - interval '1 day')",
            (world.sandbox.organization_id, clinic_record, holder, world.agent_id),
        )
        renewed = await client.post(
            "/v1/parties/representations/by-holder-contact",
            json={
                "representative_contact": f"whatsapp:{OTHER}",
                "representative_display_name": "Juan",
                "scopes": ["appointments.manage"],
                "valid_days": 30,
            },
            headers=_h("agent", HOLDER, key=True),
        )
        assert renewed.status_code == 201, renewed.text
        statuses = e2e_admin_conn.execute(
            "SELECT status, provenance_reference FROM request_engine.party_representations "
            "WHERE represented_party_id = %s AND scope_key = 'appointments.manage' "
            "ORDER BY created_at",
            (holder,),
        ).fetchall()
        assert [s[0] for s in statuses] == ["revoked", "active"]

        # The client's relationships are staff-only: the patient assistant is refused.
        links = await client.get(f"/v1/parties/{holder}/relationships", headers=_h("agent", None))
        assert links.status_code == 403, links.text
        assert links.json()["error"]["code"] == "party_authority_staff_only"
