"""The assistant as the holder's secretary (E1-E6) over HTTP on PostgreSQL 18.

Protected guarantees: INV-CHANNEL-POSSESSION-001, INV-RESERVATION-BOOKED-BY-001,
INV-HOLDER-RESERVATIONS-001, INV-THIRD-PARTY-CONSENT-001 (hint mode), INV-AUTHORITY-001.

Plausible defects that must turn this red:

* a WhatsApp number shared by several Parties (one phone per family) becoming the
  holder of any of them, or a number possessed after 180 days of silence (recycled
  number) still counting, being refreshed or moving to a newly registered Party;
* booked-by authority reaching a Reservation the sender did not book, or another
  number managing it;
* ``appointments_list_mine`` / ``appointments_read`` showing appointments of somebody
  the sender neither holds, represents nor booked for, or working without the header;
* the hint-mode consent request revealing whether the holder has an appointment, or
  executing anything before the holder's yes; the desired time not resolved at accept.

Execution boundary: the real application over ASGI with the least-privilege runtime
role. Preconditions (tenant, Parties and contact points as reception registered them,
and one deliberately aged possession timestamp) use the admin connection; outcomes are
produced through HTTP and read back from authoritative rows.
"""

from datetime import UTC, datetime, timedelta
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
        "requests.request_third_party_consent",
        "requests.respond_third_party_consent",
        "requests.read_third_party_consent",
    }
)
JUAN, ANA, PEDRO = "+18095550101", "+18095550202", "+18095550404"
DAY = datetime(2030, 1, 7, 13, 0, tzinfo=UTC)  # Monday 09:00 in Santo Domingo


class World:
    def __init__(self, conn: PgConnection, sandbox: TenantSandbox) -> None:
        self.conn = conn
        self.sandbox = sandbox
        org = sandbox.organization_id
        self.agent_id = self._id(
            "INSERT INTO request_engine.principals (organization_id, principal_kind, "
            "external_subject) VALUES (%s, 'agent', %s) RETURNING id",
            (org, f"secretary-{uuid4().hex}"),
        )
        self.juan, self.ana, self.mia = (self._party(n) for n in ("Juan", "Ana", "Mia"))
        self.juan_phone = self._contact(self.juan, JUAN)
        self.ana_phone = self._contact(self.ana, ANA)
        # One phone per family: the child registered with the mother's number.
        self.mia_phone = self._contact(self.mia, ANA)

        def actor(capabilities: frozenset[str]) -> ActorContext:
            return ActorContext(
                organization_id=org,
                principal_id=self.agent_id,
                capabilities=capabilities,
                principal_kind=PrincipalKind.AGENT,
            )

        self.actors = {
            "agent": actor(AGENT),
            "override": actor(AGENT | {"appointments.subject_override"}),
        }

    def _id(self, sql: str, params: tuple[object, ...]) -> UUID:
        row = self.conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
        assert row is not None
        return cast(UUID, row[0])

    def _party(self, name: str) -> UUID:
        return self._id(
            "INSERT INTO request_engine.parties (organization_id, party_kind, display_name, "
            "source_kind) VALUES (%s, 'person', %s, 'operator') RETURNING id",
            (self.sandbox.organization_id, name),
        )

    def _contact(self, party_id: UUID, value: str) -> UUID:
        return self._id(
            "INSERT INTO request_engine.party_contact_points (organization_id, party_id, "
            "channel, normalized_value, verified, source_kind) "
            "VALUES (%s, %s, 'whatsapp', %s, true, 'operator') RETURNING id",
            (self.sandbox.organization_id, party_id, value),
        )

    def possession(self, contact_point_id: UUID) -> tuple[Any, ...]:
        row = self.conn.execute(
            "SELECT possession_method, possession_last_attested_at IS NOT NULL "
            "FROM request_engine.party_contact_points WHERE id = %s",
            (contact_point_id,),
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


async def _slots(client: AsyncClient, sandbox: TenantSandbox) -> list[dict[str, Any]]:
    response = await client.get(
        "/v1/appointments/slots",
        params={
            "offering_version_id": str(sandbox.offering_version_id),
            "location_id": str(sandbox.location_id),
            "window_start": DAY.isoformat(),
            "window_end": (DAY + timedelta(hours=3)).isoformat(),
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


def _mode(conn: PgConnection, command: str, reservation_id: object) -> str:
    row = conn.execute(
        "SELECT details->'subject_authority'->>'mode' FROM request_engine.audit_records "
        "WHERE command_name = %s AND aggregate_id = %s ORDER BY created_at DESC LIMIT 1",
        (command, UUID(str(reservation_id))),
    ).fetchone()
    assert row is not None
    return cast(str, row[0])


async def _mine(client: AsyncClient, contact: str | None) -> Any:
    return await client.get(
        "/v1/appointments/mine",
        params={
            "window_start": (DAY - timedelta(days=1)).isoformat(),
            "window_end": (DAY + timedelta(days=30)).isoformat(),
        },
        headers=_h("agent", contact),
    )


@pytest.mark.asyncio
async def test_channel_possession_booked_by_and_holder_listing(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "secretary"))
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await _slots(client, world.sandbox)

        # E5: Juan writes from the only Party that lists his number: channel possession,
        # and the agent books with Juan's own authority, without the override.
        assert world.possession(world.juan_phone) == (None, False)
        juan_booked = await _book(client, slots[0], world.juan, "agent", JUAN)
        assert juan_booked.status_code in (200, 201), juan_booked.text
        juan_reservation = juan_booked.json()
        assert world.possession(world.juan_phone) == ("channel_attested", True)
        assert _mode(e2e_admin_conn, "booking.book_appointment", juan_reservation["id"]) == (
            "holder_contact"
        )
        booked_by = e2e_admin_conn.execute(
            "SELECT booked_by_contact_channel, booked_by_contact_value, booked_by_party_id "
            "FROM request_engine.reservations WHERE id = %s",
            (UUID(juan_reservation["id"]),),
        ).fetchone()
        assert booked_by == ("whatsapp", JUAN, world.juan)

        # A family number listed by two Parties proves nobody's identity: nobody becomes
        # its holder. Since T0 (owner 2026-11-10) the mother may still *book* for the
        # child, because the child's record lists the number that writes
        # (``listed_contact``, book only), without the operator override.
        mia_booked = await _book(client, slots[1], world.mia, "agent", ANA)
        assert mia_booked.status_code in (200, 201), mia_booked.text
        assert _mode(e2e_admin_conn, "booking.book_appointment", mia_booked.json()["id"]) == (
            "listed_contact"
        )
        assert world.possession(world.ana_phone) == (None, False)
        assert world.possession(world.mia_phone) == (None, False)

        # E6: the mother then manages that booking from the same number (the child has
        # no number of her own); another number cannot.
        mia_reservation = mia_booked.json()
        row = e2e_admin_conn.execute(
            "SELECT booked_by_contact_value, booked_by_party_id FROM request_engine.reservations "
            "WHERE id = %s",
            (UUID(mia_reservation["id"]),),
        ).fetchone()
        assert row == (ANA, None)

        # E1 + E2: what each sender sees, and only that.
        assert (await _mine(client, None)).status_code == 400
        too_wide = await client.get(
            "/v1/appointments/mine",
            params={
                "window_start": DAY.isoformat(),
                "window_end": (DAY + timedelta(days=183)).isoformat(),
            },
            headers=_h("agent", JUAN),
        )
        assert too_wide.status_code == 422, too_wide.text
        juan_mine = (await _mine(client, JUAN)).json()
        assert [(r["id"], r["authority_mode"], r["subject_display_name"]) for r in juan_mine] == [
            (juan_reservation["id"], "holder_contact", "Juan")
        ]
        assert juan_mine[0]["offering"]["offering_version_id"] == str(
            world.sandbox.offering_version_id
        )
        ana_mine = (await _mine(client, ANA)).json()
        assert [(r["id"], r["authority_mode"]) for r in ana_mine] == [
            (mia_reservation["id"], "booked_by")
        ]
        read_by_booker = await client.get(
            f"/v1/appointments/{mia_reservation['id']}", headers=_h("agent", ANA)
        )
        assert read_by_booker.status_code == 200, read_by_booker.text
        read_by_stranger = await client.get(
            f"/v1/appointments/{mia_reservation['id']}", headers=_h("agent", JUAN)
        )
        assert read_by_stranger.status_code == 403, read_by_stranger.text

        stranger_cancel = await client.post(
            f"/v1/appointments/{mia_reservation['id']}/cancel",
            json={"expected_revision": mia_reservation["revision"]},
            headers=_h("agent", JUAN, key=True),
        )
        assert stranger_cancel.status_code == 403, stranger_cancel.text
        mother_cancel = await client.post(
            f"/v1/appointments/{mia_reservation['id']}/cancel",
            json={"expected_revision": mia_reservation["revision"]},
            headers=_h("agent", ANA, key=True),
        )
        assert mother_cancel.status_code == 200, mother_cancel.text
        assert _mode(e2e_admin_conn, "booking.cancel_reservation", mia_reservation["id"]) == (
            "booked_by"
        )

        # E5 on registration: a Party registered from its own WhatsApp number.
        registered = await client.post(
            "/v1/parties",
            json={
                "party_kind": "person",
                "display_name": "Pedro",
                "contact_points": [
                    {"channel": "whatsapp", "value": PEDRO, "listed_for_another": False}
                ],
            },
            headers=_h("agent", PEDRO, key=True),
        )
        assert registered.status_code == 201, registered.text
        pedro_phone = e2e_admin_conn.execute(
            "SELECT id FROM request_engine.party_contact_points WHERE normalized_value = %s",
            (PEDRO,),
        ).fetchone()
        assert pedro_phone is not None
        assert world.possession(cast(UUID, pedro_phone[0])) == ("channel_attested", True)

        # Recycled number: 200 days of silence. The lapsed possession grants nothing, is
        # not refreshed by the next message and does not move to a new Party.
        e2e_admin_conn.execute(
            "UPDATE request_engine.party_contact_points SET possession_last_attested_at = "
            "clock_timestamp() - interval '200 days', possession_verified_at = "
            "clock_timestamp() - interval '400 days' WHERE id = %s",
            (world.juan_phone,),
        )
        aged = e2e_admin_conn.execute(
            "SELECT possession_last_attested_at FROM request_engine.party_contact_points "
            "WHERE id = %s",
            (world.juan_phone,),
        ).fetchone()
        # Juan's own recent booking stays manageable as booked_by, not as holder.
        assert [r["authority_mode"] for r in (await _mine(client, JUAN)).json()] == ["booked_by"]
        lapsed = await _book(client, slots[2], world.juan, "agent", JUAN)
        assert lapsed.status_code == 403, lapsed.text
        newcomer = await client.post(
            "/v1/parties",
            json={
                "party_kind": "person",
                "display_name": "Nuevo dueño del número",
                "contact_points": [
                    {"channel": "whatsapp", "value": JUAN, "listed_for_another": False}
                ],
            },
            headers=_h("agent", JUAN, key=True),
        )
        assert newcomer.status_code == 201, newcomer.text
        holders = e2e_admin_conn.execute(
            "SELECT party_id, possession_method, possession_last_attested_at "
            "FROM request_engine.party_contact_points "
            "WHERE normalized_value = %s AND possession_verified_at IS NOT NULL",
            (JUAN,),
        ).fetchall()
        assert holders == [(world.juan, "channel_attested", aged[0] if aged else None)]
        # Booked-by has the same 180-day bound.
        e2e_admin_conn.execute(
            "UPDATE request_engine.reservations SET created_at = created_at - "
            "interval '200 days' WHERE id = %s",
            (UUID(juan_reservation["id"]),),
        )
        assert (await _mine(client, JUAN)).json() == []
        # Booked-by provenance cannot be rewritten to grant somebody else authority.
        with pytest.raises(psycopg.errors.CheckViolation):
            e2e_admin_conn.execute(
                "UPDATE request_engine.reservations SET booked_by_contact_value = %s WHERE id = %s",
                (ANA, UUID(juan_reservation["id"])),
            )


@pytest.mark.asyncio
async def test_third_party_asks_by_holder_number_and_day_without_learning_anything(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    world = World(e2e_admin_conn, seed_tenant_sandbox(e2e_admin_conn, "secretary-ask"))
    async with client_with_actors(e2e_session_factory, world.actors) as client:
        slots = await _slots(client, world.sandbox)
        booked = await _book(client, slots[0], world.juan, "agent", JUAN)
        assert booked.status_code in (200, 201), booked.text
        reservation = booked.json()

        def count() -> int:
            row = e2e_admin_conn.execute(
                "SELECT count(*) FROM request_engine.third_party_consent_requests"
            ).fetchone()
            assert row is not None
            return int(row[0])

        async def ask(holder: str, local_date: str) -> Any:
            return await client.post(
                "/v1/third-party-consent-requests/by-holder-contact",
                json={
                    "holder_contact": f"whatsapp:{holder}",
                    "hint": {"local_date": local_date},
                    "action": "reschedule",
                    "desired": {"local_date": "2030-01-07", "local_time": "10:30"},
                    "requester_display_name": "Ana, dice ser la esposa",
                },
                headers=_h("agent", ANA, key=True),
            )

        # Same answer whether nothing matches (unknown number, wrong day) or something does.
        unknown = await ask("+18095559999", "2030-01-07")
        wrong_day = await ask(JUAN, "2030-01-08")
        assert (unknown.status_code, unknown.json()) == (202, {"status": "accepted"})
        assert (wrong_day.status_code, wrong_day.json()) == (202, {"status": "accepted"})
        assert count() == 0
        matched = await ask(JUAN, "2030-01-07")
        assert (matched.status_code, matched.json()) == (202, {"status": "accepted"})
        assert count() == 1
        # Nothing changed yet.
        row = e2e_admin_conn.execute(
            "SELECT lower(during), revision FROM request_engine.reservations WHERE id = %s",
            (UUID(reservation["id"]),),
        ).fetchone()
        assert row == (DAY, reservation["revision"])

        # E4: the holder sees it in his own chat; the requester's number sees nothing.
        assert (
            await client.get("/v1/third-party-consent-requests/mine", headers=_h("agent", ANA))
        ).json() == []
        pending = (
            await client.get("/v1/third-party-consent-requests/mine", headers=_h("agent", JUAN))
        ).json()
        assert len(pending) == 1
        item = pending[0]
        assert item["action"] == "reschedule"
        assert item["requester_display_name"] == "Ana, dice ser la esposa"
        assert item["desired"] == {"local_date": "2030-01-07", "local_time": "10:30"}
        assert item["appointment"]["reservation_id"] == reservation["id"]
        assert datetime.fromisoformat(item["appointment"]["start_at"]) == DAY

        accepted = await client.post(
            f"/v1/third-party-consent-requests/{item['consent_request_id']}/respond",
            json={"response": "accepted", "expected_revision": item["expected_revision"]},
            headers=_h("agent", JUAN, key=True),
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["status"] == "executed", accepted.json()
        moved = e2e_admin_conn.execute(
            "SELECT lower(during) FROM request_engine.reservations WHERE id = %s",
            (UUID(reservation["id"]),),
        ).fetchone()
        assert moved == (DAY + timedelta(minutes=90),)  # 10:30 local
        assert (
            await client.get("/v1/third-party-consent-requests/mine", headers=_h("agent", JUAN))
        ).json() == []
