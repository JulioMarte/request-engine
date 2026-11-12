"""Staff act through the business AGENT with exactly their own delegated authority (E1).

Protected guarantees: INV-STAFF-DELEGATION-001 (delegated = delegation ∩ the HUMAN
delegator's current operational grants, never unioned with the agent's standing
authority; the delegator's Representations count; fail closed; both principals
audited), INV-AUTHORITY-001 and INV-AGENT-RISK-001.

Plausible defects this proof catches: a receptionist unable to connect because staff
grants are non-delegable; the agent's own Representation (or none) evaluated instead of
the owner's, so configuration fails under delegation; standing grants leaking into
delegated mode; a role change not reaching the next request; front-desk floor commands
left unclassified (always denied) or admitted without a delegation; the HUMAN-only
subject change refusing a delegated staff member or admitting the bare agent; revoked,
expired, foreign or another agent's delegation accepted; audit records that name only
the agent. Everything runs through the real native HTTP stack on the restricted runtime
login; the admin connection is only an oracle.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response
from psycopg import Connection

from request_engine.entrypoints.http.app import create_native_app
from request_engine.platform.db.session import SessionFactory

from .booking_world_support import (
    create_location,
    create_offering,
    create_resource,
    create_resource_capability,
    find_slots,
    set_booking_policy,
    set_booking_terms,
    set_location_hours,
)
from .staff_delegation_support import (
    DELEGATION_HEADER,
    OWNER_DELEGATED,
    PROFESIONAL,
    RECEPCION,
    StaffDelegationWorld,
    build_staff_delegation_world,
    delegate_to_agent,
    delegation_id_for,
    headers,
    ikey,
    native_authority,
    replace_staff_authority,
)

PgConnection = Connection[Any]
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.postgres,
    pytest.mark.security,
    pytest.mark.invariant,
]
_SIGNING_KEY = b"staff-delegation-via-agent-e2e-signing-key-v1"


@asynccontextmanager
async def _clients(
    session_factory: SessionFactory, conn: PgConnection
) -> AsyncGenerator[tuple[AsyncClient, StaffDelegationWorld, Any]]:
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
        yield client, world, app


@asynccontextmanager
async def _as_agent(
    app: Any, world: StaffDelegationWorld, delegation_id: UUID
) -> AsyncGenerator[AsyncClient]:
    """The agent's HTTP client: its own workload token plus one delegation header."""

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={DELEGATION_HEADER: str(delegation_id)},
    ) as client:
        yield client


def _code(response: Response) -> str:
    return cast(str, response.json()["error"]["code"])


def _audit(conn: PgConnection, delegation_id: UUID) -> list[tuple[Any, ...]]:
    return conn.execute(
        """
        SELECT command_name, actor_principal_id,
               correlation_data->>'delegator_principal_id', correlation_data->>'principal_kind'
          FROM request_engine.audit_records
         WHERE correlation_data->>'delegation_id' = %s
         ORDER BY created_at
        """,
        (str(delegation_id),),
    ).fetchall()


async def _register_patient(
    client: AsyncClient, world: StaffDelegationWorld, delegation_id: UUID, name: str
) -> UUID:
    response = await client.post(
        "/v1/parties",
        headers=headers(
            world.agent_token, world.organization_id, ikey("patient"), delegation_id=delegation_id
        ),
        json={"display_name": name},
    )
    assert response.status_code == 201, response.text
    return UUID(cast(str, response.json()["party_id"]))


@pytest.mark.asyncio
async def test_owner_configures_a_location_from_scratch_and_runs_the_day_through_the_agent(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    async with _clients(e2e_session_factory, conn) as (client, world, app):
        org, party = world.organization_id, world.business_party_id
        # Without a delegation the agent has neither the capability nor a Representation.
        refused = await client.post(
            "/v1/operations/locations",
            headers=headers(world.agent_token, org, ikey("location")),
            json={
                "authority_party_id": str(party),
                "location_key": "standing-attempt",
                "display_name": "Should not exist",
                "timezone": "America/Santo_Domingo",
            },
        )
        assert refused.status_code == 403, refused.text
        assert _code(refused) == "capability_required"

        owner_delegation = await delegation_id_for(
            client, world, token=world.owner_token, capabilities=OWNER_DELEGATED
        )
        agent = world.agent_token
        async with _as_agent(app, world, owner_delegation) as delegated:
            # Whose authority counts: the owner's relationships, not the agent's (none).
            self_read = await delegated.get("/v1/me/authority", headers=headers(agent, org))
            assert self_read.status_code == 200, self_read.text
            assert self_read.json()["principal_id"] == str(world.owner_id)
            assert {
                (row["represented_party_id"], row["scope_key"])
                for row in self_read.json()["representations"]
            } >= {
                (str(party), "operations.manage_profile"),
                (str(party), "operations.manage_supply"),
            }

            # «Configurar una sede desde cero» with the panel's own operations.
            location_id = await create_location(
                delegated, token=agent, organization_id=org, authority_party_id=party
            )
            await set_location_hours(
                delegated,
                token=agent,
                organization_id=org,
                authority_party_id=party,
                location_id=location_id,
            )
            capability_id = await create_resource_capability(
                delegated, token=agent, organization_id=org, authority_party_id=party
            )
            offering_id, version_id = await create_offering(
                delegated,
                token=agent,
                organization_id=org,
                authority_party_id=party,
                capability_id=capability_id,
            )
            await set_booking_policy(
                delegated,
                token=agent,
                organization_id=org,
                authority_party_id=party,
                offering_version_id=version_id,
            )
            await set_booking_terms(
                delegated,
                token=agent,
                organization_id=org,
                authority_party_id=party,
                offering_version_id=version_id,
            )
            await create_resource(
                delegated,
                token=agent,
                organization_id=org,
                authority_party_id=party,
                location_id=location_id,
                capability_id=capability_id,
            )
            queue = await delegated.post(
                "/v1/queues",
                headers=headers(agent, org, ikey("queue")),
                json={
                    "authority_party_id": str(party),
                    "location_id": str(location_id),
                    "offering_id": str(offering_id),
                    "queue_key": f"walk-in-{uuid4().hex[:8]}",
                    "display_name": "Llegada sin cita",
                },
            )
            assert queue.status_code == 201, queue.text
            quiet = await delegated.put(
                "/v1/communications/quiet-hours",
                headers=headers(agent, org, ikey("quiet")),
                json={
                    "authority_party_id": str(party),
                    "enabled": True,
                    "local_start": "21:00:00",
                    "local_end": "07:00:00",
                    "expected_revision": 0,
                },
            )
            assert quiet.status_code in {200, 201}, quiet.text

            # Appointments as staff: book for a patient, reschedule, change subject, cancel.
            ana = await _register_patient(delegated, world, owner_delegation, "Ana Pérez")
            pedro = await _register_patient(delegated, world, owner_delegation, "Pedro Pérez")
            slots = await find_slots(
                delegated,
                token=agent,
                organization_id=org,
                offering_version_id=version_id,
                location_id=location_id,
            )
            assert len(slots) >= 2
            booked = await delegated.post(
                "/v1/appointments",
                headers=headers(agent, org, ikey("book")),
                json={"option_id": slots[0]["option_id"], "subject_party_id": str(pedro)},
            )
            assert booked.status_code == 201, booked.text
            reservation_id = booked.json()["id"]
            moved = await delegated.post(
                f"/v1/appointments/{reservation_id}/reschedule",
                headers=headers(agent, org, ikey("reschedule")),
                json={
                    "option_id": slots[1]["option_id"],
                    "expected_revision": booked.json()["revision"],
                },
            )
            assert moved.status_code == 200, moved.text
            # The bare agent never re-assigns whose appointment it is.
            bare = await client.post(
                f"/v1/appointments/{reservation_id}/change-subject",
                headers=headers(agent, org, ikey("subject-bare")),
                json={"subject_party_id": str(ana), "expected_revision": moved.json()["revision"]},
            )
            assert bare.status_code == 403, bare.text
            changed = await delegated.post(
                f"/v1/appointments/{reservation_id}/change-subject",
                headers=headers(agent, org, ikey("subject")),
                json={
                    "subject_party_id": str(ana),
                    "expected_revision": moved.json()["revision"],
                    "reason": "Pedro reservó para su esposa",
                },
            )
            assert changed.status_code == 200, changed.text
            assert changed.json()["subject_party_id"] == str(ana)
            cancelled = await delegated.post(
                f"/v1/appointments/{reservation_id}/cancel",
                headers=headers(agent, org, ikey("cancel")),
                json={"expected_revision": changed.json()["revision"], "reason": "owner asked"},
            )
            assert cancelled.status_code == 200, cancelled.text

        # Oracle: authoritative state and the dual attribution.
        row = conn.execute(
            "SELECT subject_party_id, status FROM request_engine.reservations WHERE id = %s",
            (UUID(reservation_id),),
        ).fetchone()
        assert row is not None and row[0] == ana and row[1] == "cancelled"
        audited = _audit(conn, owner_delegation)
        assert audited, "delegated commands must be audited with the delegation"
        assert {actor for _, actor, _, _ in audited} == {world.agent_id}
        assert {delegator for _, _, delegator, _ in audited} == {str(world.owner_id)}
        assert {kind for _, _, _, kind in audited} == {"agent"}
        assert len({command for command, _, _, _ in audited}) >= 5
        # A standing (undelegated) agent call never carries delegation provenance.
        assert conn.execute(
            "SELECT count(*) FROM request_engine.audit_records WHERE organization_id = %s "
            "AND actor_principal_id = %s AND NOT correlation_data ? 'delegation_id'",
            (org, world.agent_id),
        ).fetchone() == (0,)


async def _setup_queue(
    client: AsyncClient, app: Any, world: StaffDelegationWorld
) -> tuple[UUID, UUID]:
    """The owner (through the agent) creates a location, an offering and a walk-in queue."""

    org, party, agent = world.organization_id, world.business_party_id, world.agent_token
    owner_delegation = await delegation_id_for(
        client, world, token=world.owner_token, capabilities=OWNER_DELEGATED
    )
    async with _as_agent(app, world, owner_delegation) as delegated:
        location_id = await create_location(
            delegated, token=agent, organization_id=org, authority_party_id=party
        )
        capability_id = await create_resource_capability(
            delegated, token=agent, organization_id=org, authority_party_id=party
        )
        offering_id, _ = await create_offering(
            delegated,
            token=agent,
            organization_id=org,
            authority_party_id=party,
            capability_id=capability_id,
        )
        queue = await delegated.post(
            "/v1/queues",
            headers=headers(agent, org, ikey("queue")),
            json={
                "authority_party_id": str(party),
                "location_id": str(location_id),
                "offering_id": str(offering_id),
                "queue_key": f"walk-in-{uuid4().hex[:8]}",
                "display_name": "Llegada sin cita",
            },
        )
        assert queue.status_code == 201, queue.text
        return UUID(cast(str, queue.json()["queue_id"])), offering_id


@pytest.mark.asyncio
async def test_front_desk_and_professional_get_exactly_their_role_never_more(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    async with _clients(e2e_session_factory, conn) as (client, world, app):
        org, party, agent = world.organization_id, world.business_party_id, world.agent_token
        queue_id, offering_id = await _setup_queue(client, app, world)

        # Staff grants are non-delegable; a delegation to the business AGENT still works...
        rec_delegation = await delegation_id_for(
            client, world, token=world.recepcion_token, capabilities=RECEPCION[:-2]
        )
        # ...but never to another HUMAN (the delegable-only ceiling stays for that path),
        to_human = await delegate_to_agent(
            client,
            world,
            token=world.recepcion_token,
            capabilities=("queue.staff_read",),
            delegate_principal_id=world.profesional_id,
        )
        assert (to_human.status_code, _code(to_human)) == (403, "delegation_forbidden")
        # and never beyond the person's own grants.
        beyond = await delegate_to_agent(
            client, world, token=world.recepcion_token, capabilities=("catalog.manage",)
        )
        assert (beyond.status_code, _code(beyond)) == (403, "delegation_forbidden")

        async with _as_agent(app, world, rec_delegation) as rec:
            patient = await _register_patient(rec, world, rec_delegation, "Rosa Díaz")
            checked_in = await rec.post(
                f"/v1/queues/{queue_id}/check-in",
                headers=headers(agent, org, ikey("check-in")),
                json={"subject_party_id": str(patient), "offering_id": str(offering_id)},
            )
            assert checked_in.status_code == 201, checked_in.text
            board = await rec.get(f"/v1/queues/{queue_id}/staff", headers=headers(agent, org))
            assert board.status_code == 200, board.text
            called = await rec.post(
                f"/v1/queues/{queue_id}/call-next", headers=headers(agent, org, ikey("call"))
            )
            assert called.status_code == 200, called.text
            assert called.json()["id"] == checked_in.json()["id"]
            # Configuration is not front-desk work.
            config = await rec.post(
                "/v1/operations/locations",
                headers=headers(agent, org, ikey("location")),
                json={
                    "authority_party_id": str(party),
                    "location_key": "rec-attempt",
                    "display_name": "Recepción no configura",
                    "timezone": "America/Santo_Domingo",
                },
            )
            assert config.status_code == 403, config.text
            assert _code(config) == "capability_required"
            catalog = await rec.get("/v1/operation-catalog", headers=headers(agent, org))
            assert catalog.status_code == 200, catalog.text
            listed = {op["operation_id"] for op in catalog.json()["operations"]}
            assert {"queue_call_next", "queue_entry_return_to_waiting"} <= listed
            assert "catalog_location_create" not in listed

        # Without a delegation the same agent cannot run the floor (unclassified for it).
        standing = await client.post(
            f"/v1/queues/{queue_id}/call-next", headers=headers(agent, org, ikey("call-bare"))
        )
        assert standing.status_code == 403, standing.text

        # The owner takes «llamar al siguiente» away from the receptionist: at once.
        await replace_staff_authority(
            client,
            conn,
            owner=world.owner_token,
            organization_id=org,
            membership_id=world.recepcion_membership_id,
            principal_id=world.recepcion_id,
            capabilities=tuple(key for key in RECEPCION if key != "queue.call_next"),
        )
        async with _as_agent(app, world, rec_delegation) as rec:
            lost = await rec.post(
                f"/v1/queues/{queue_id}/call-next", headers=headers(agent, org, ikey("call-2"))
            )
            assert lost.status_code == 403, lost.text
            assert _code(lost) == "capability_required"

        # The professional: reads the board and calls, never checks in or registers, even
        # though the agent itself holds a standing parties.register grant (no union).
        pro_delegation = await delegation_id_for(
            client, world, token=world.profesional_token, capabilities=PROFESIONAL[:-2]
        )
        async with _as_agent(app, world, pro_delegation) as pro:
            board = await pro.get(f"/v1/queues/{queue_id}/staff", headers=headers(agent, org))
            assert board.status_code == 200, board.text
            register = await pro.post(
                "/v1/parties",
                headers=headers(agent, org, ikey("pro-register")),
                json={"display_name": "No debe existir"},
            )
            assert register.status_code == 403, register.text
            assert _code(register) == "capability_required"
            check_in = await pro.post(
                f"/v1/queues/{queue_id}/check-in",
                headers=headers(agent, org, ikey("pro-check-in")),
                json={"subject_party_id": str(uuid4()), "offering_id": str(offering_id)},
            )
            assert check_in.status_code == 403, check_in.text
        assert conn.execute(
            "SELECT count(*) FROM request_engine.parties WHERE organization_id = %s "
            "AND display_name = 'No debe existir'",
            (org,),
        ).fetchone() == (0,)
        # The standing grant still works without the header (it was never removed).
        standing_register = await client.post(
            "/v1/parties",
            headers=headers(agent, org, ikey("standing-register")),
            json={"display_name": "Paciente nuevo"},
        )
        assert standing_register.status_code == 201, standing_register.text


@pytest.mark.asyncio
async def test_revoked_expired_unknown_foreign_and_human_delegations_fail_closed(
    e2e_admin_conn: PgConnection,
    e2e_session_factory: SessionFactory,
) -> None:
    conn = e2e_admin_conn
    async with _clients(e2e_session_factory, conn) as (client, world, _app):
        org, agent = world.organization_id, world.agent_token
        delegation = await delegation_id_for(
            client, world, token=world.recepcion_token, capabilities=("queue.list",)
        )
        expired = await delegate_to_agent(
            client,
            world,
            token=world.recepcion_token,
            capabilities=("queue.list",),
            expires_in=timedelta(minutes=30),
            not_before_offset=timedelta(hours=2),
        )
        assert expired.status_code == 201, expired.text

        async def attempt(delegation_id: UUID | str) -> Response:
            return await client.get(
                "/v1/queues",
                headers={**headers(agent, org), DELEGATION_HEADER: str(delegation_id)},
            )

        ok = await attempt(delegation)
        assert ok.status_code == 200, ok.text
        for bad in (UUID(expired.json()["delegation_id"]), uuid4(), "not-a-uuid"):
            response = await attempt(bad)
            assert response.status_code == 403, response.text
            assert _code(response) == "delegation_invalid"

        # Another tenant's delegation is invisible here.
        async with _clients(e2e_session_factory, conn) as (other_client, other_world, _):
            foreign = await delegation_id_for(
                other_client,
                other_world,
                token=other_world.owner_token,
                capabilities=("queue.list",),
            )
        response = await attempt(foreign)
        assert (response.status_code, _code(response)) == (403, "delegation_invalid")

        # A HUMAN cannot present a delegation (only AGENT principals execute under one).
        human = await client.get(
            "/v1/queues",
            headers={**headers(world.owner_token, org), DELEGATION_HEADER: str(delegation)},
        )
        assert (human.status_code, _code(human)) == (403, "delegation_invalid")

        revoked = await client.post(
            f"/v1/delegations/{delegation}/revoke",
            headers=headers(world.recepcion_token, org, ikey("revoke")),
            json={"expected_revision": 1, "provenance_reference": "staff-unlinked-whatsapp"},
        )
        assert revoked.status_code == 200, revoked.text
        after = await attempt(delegation)
        assert (after.status_code, _code(after)) == (403, "delegation_invalid")
