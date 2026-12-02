"""Staff correct an appointment's visit kind (owner 2026-11-20, ``appointments_change_visit_kind``).

Booked as a patient by mistake (or the other way round), the desk fixes the mark instead of
cancelling and booking again. Protected guarantee: INV-RESERVATION-VISIT-KIND-CHANGE-001.

Plausible defects that must turn this red:

* the answer says ``medical_visitor`` but the stored row (what queue admission reads) did
  not change, so the checked-in visitor stays in the appointment tier, or a corrected
  patient still becomes a visitor turn;
* time, subject or claims moving with the kind; no revision bump; a replay applying twice;
* the assistant on its own authority changing it; a stale revision, the same kind, a
  cancelled appointment or an already checked-in one accepted (the queue decided that
  turn's priority at arrival).

Execution boundary: owner HTTP operations on the real runtime and PostgreSQL 18. Oracles:
authoritative ``reservations``, ``audit_records``, ``outbox_messages`` and
``queue_entry_priorities`` rows read with the admin connection.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from request_engine.entrypoints.http.app import create_native_app
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext, PrincipalKind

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
from .f3_acceptance_assertions import acceptance_actor, seed_walk_in_subject
from .operational_support import PgConnection
from .reservation_day_support import move_reservation_to_later_today
from .staff_delegation_support import (
    OWNER_DELEGATED,
    PROFESIONAL,
    RECEPCION,
    StaffDelegationWorld,
    build_staff_delegation_world,
    delegation_id_for,
    headers,
    ikey,
    native_authority,
)
from .tenant_sandbox import TenantSandbox, auth, client_with_actors, first_slot, seed_tenant_sandbox

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
    pytest.mark.adversarial,
    pytest.mark.security,
]

AGENT_TOKEN = "visit-kind-agent"


def _actors(sandbox: TenantSandbox) -> dict[str, ActorContext]:
    base = acceptance_actor(sandbox)
    caps = base.capabilities | {"appointments.change_subject", "appointments.cancel"}
    return {
        sandbox.token: ActorContext(base.organization_id, base.principal_id, caps),
        # The assistant on its own authority, even holding the capability.
        AGENT_TOKEN: ActorContext(
            base.organization_id, base.principal_id, caps, principal_kind=PrincipalKind.AGENT
        ),
    }


async def _book(
    client: AsyncClient, sandbox: TenantSandbox, party_id: UUID, kind: str
) -> dict[str, Any]:
    slot = await first_slot(client, sandbox)
    response = await client.post(
        "/v1/appointments",
        json={
            "option_id": slot["option_id"],
            "subject_party_id": str(party_id),
            "visit_kind": kind,
        },
        headers=auth(sandbox, idempotency_key=f"book-{uuid4().hex}"),
    )
    assert response.status_code == 201, response.text
    return cast(dict[str, Any], response.json())


async def _change(
    client: AsyncClient,
    sandbox: TenantSandbox,
    reservation_id: str,
    body: dict[str, Any],
    *,
    key: str | None = None,
    token: str | None = None,
) -> Any:
    headers = auth(sandbox, idempotency_key=key or f"kind-{uuid4().hex}")
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return await client.post(
        f"/v1/appointments/{reservation_id}/visit-kind", json=body, headers=headers
    )


async def _check_in(
    client: AsyncClient, sandbox: TenantSandbox, party_id: UUID, reservation_id: str
) -> str:
    response = await client.post(
        f"/v1/queues/{sandbox.queue_id}/check-in",
        json={"subject_party_id": str(party_id), "reservation_id": reservation_id},
        headers=auth(sandbox, idempotency_key=f"check-in-{uuid4().hex}"),
    )
    assert response.status_code == 201, response.text
    return cast(str, response.json()["id"])


def _row(conn: PgConnection, reservation_id: str) -> tuple[Any, ...]:
    row = conn.execute(
        "SELECT visit_kind, revision, subject_party_id, lower(during), upper(during) "
        "FROM request_engine.reservations WHERE id = %s",
        (reservation_id,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def _priorities(conn: PgConnection, entry_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT priority FROM request_engine.queue_entry_priorities WHERE queue_entry_id = %s",
        (entry_id,),
    ).fetchall()
    return [row[0] for row in rows]


def _reason(response: Any) -> tuple[int, str, object]:
    error = response.json()["error"]
    return response.status_code, error["code"], error["details"].get("reason")


@pytest.mark.asyncio
async def test_patient_corrected_to_visitor_gets_the_visitor_turn_and_is_locked_after_arrival(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    conn = e2e_admin_conn
    clinic = seed_tenant_sandbox(conn, "visit-kind-fix")
    async with client_with_actors(e2e_session_factory, _actors(clinic)) as client:
        booked = await _book(client, clinic, clinic.party_id, "patient")
        rid = booked["id"]
        before = _row(conn, rid)
        assert before[0] == "patient"
        body = {
            "visit_kind": "medical_visitor",
            "expected_revision": booked["revision"],
            "reason": "Es el visitador de un laboratorio",
        }

        # The assistant on its own authority never changes it.
        refused = await _change(client, clinic, rid, body, token=AGENT_TOKEN)
        assert refused.status_code == 403, refused.text
        assert refused.json()["error"]["code"] == "human_staff_required"
        assert _row(conn, rid) == before

        key = uuid4().hex
        fixed = await _change(client, clinic, rid, body, key=key)
        assert fixed.status_code == 200, fixed.text
        assert fixed.json()["visit_kind"] == "medical_visitor"
        assert fixed.json()["revision"] == booked["revision"] + 1
        replay = await _change(client, clinic, rid, body, key=key)
        assert replay.status_code == 200 and replay.json() == fixed.json()
        corrected = _row(conn, rid)

        # Its day comes (the queue admits an appointment only on its own day).
        move_reservation_to_later_today(conn, rid)
        entry_id = await _check_in(client, clinic, clinic.party_id, rid)
        # Arrived: the queue already decided the turn; the desk moves the turn instead.
        arrived_revision = _row(conn, rid)[1]
        late = await _change(
            client, clinic, rid, {"visit_kind": "patient", "expected_revision": arrived_revision}
        )
    assert _reason(late) == (409, "reservation_not_changeable", "checked_in"), late.text

    # Kind and one revision changed; time and patient did not; the replay changed nothing.
    assert corrected[0] == "medical_visitor"
    assert corrected[1] == before[1] + 1
    assert corrected[2:] == before[2:]
    after = _row(conn, rid)
    assert after[0] == "medical_visitor" and after[1] == arrived_revision
    assert _priorities(conn, entry_id) == ["visitor"]
    audit = conn.execute(
        "SELECT details FROM request_engine.audit_records "
        "WHERE command_name = 'booking.change_reservation_visit_kind' AND aggregate_id = %s",
        (rid,),
    ).fetchall()
    assert len(audit) == 1
    assert audit[0][0]["old_visit_kind"] == "patient"
    assert audit[0][0]["new_visit_kind"] == "medical_visitor"
    outbox = conn.execute(
        "SELECT payload FROM request_engine.outbox_messages "
        "WHERE event_type = 'reservation.visit_kind_changed.v1' AND aggregate_id = %s",
        (rid,),
    ).fetchall()
    assert [(row[0]["old_visit_kind"], row[0]["new_visit_kind"]) for row in outbox] == [
        ("patient", "medical_visitor")
    ]
    assert "reason" not in outbox[0][0]


@pytest.mark.asyncio
async def test_visitor_corrected_to_patient_and_refusals_change_nothing(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    conn = e2e_admin_conn
    clinic = seed_tenant_sandbox(conn, "visit-kind-undo")
    async with client_with_actors(e2e_session_factory, _actors(clinic)) as client:
        booked = await _book(client, clinic, clinic.party_id, "medical_visitor")
        rid = booked["id"]
        revision = booked["revision"]

        same = await _change(
            client, clinic, rid, {"visit_kind": "medical_visitor", "expected_revision": revision}
        )
        stale = await _change(
            client, clinic, rid, {"visit_kind": "patient", "expected_revision": revision + 5}
        )
        unchanged = _row(conn, rid)
        fixed = await _change(
            client, clinic, rid, {"visit_kind": "patient", "expected_revision": revision}
        )
        assert fixed.status_code == 200, fixed.text
        assert fixed.json()["visit_kind"] == "patient"
        status = await client.get(f"/v1/appointments/{rid}", headers=auth(clinic))
        assert status.status_code == 200 and status.json()["visit_kind"] == "patient"
        corrected = _row(conn, rid)
        # Corrected to a patient, the arrival (on its day) is an ordinary appointment turn.
        move_reservation_to_later_today(conn, rid)
        entry_id = await _check_in(client, clinic, clinic.party_id, rid)

        # A cancelled appointment is not corrected.
        other_party = seed_walk_in_subject(conn, clinic)
        other = await _book(client, clinic, other_party, "patient")
        cancelled = await client.post(
            f"/v1/appointments/{other['id']}/cancel",
            json={"expected_revision": other["revision"]},
            headers=auth(clinic, idempotency_key=f"cancel-{uuid4().hex}"),
        )
        assert cancelled.status_code == 200, cancelled.text
        not_confirmed = await _change(
            client,
            clinic,
            other["id"],
            {"visit_kind": "medical_visitor", "expected_revision": other["revision"] + 1},
        )
    assert _reason(same) == (409, "reservation_not_changeable", "same_kind"), same.text
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "revision_conflict"
    assert unchanged[:2] == ("medical_visitor", revision)
    assert corrected[:2] == ("patient", revision + 1)
    assert _row(conn, rid)[0] == "patient"
    assert _priorities(conn, entry_id) == []
    assert _reason(not_confirmed) == (409, "reservation_not_changeable", "not_confirmed")
    assert _row(conn, other["id"])[0] == "patient"
    assert conn.execute(
        "SELECT count(*) FROM request_engine.audit_records "
        "WHERE command_name = 'booking.change_reservation_visit_kind' AND aggregate_id = %s",
        (rid,),
    ).fetchone() == (1,)


_SIGNING_KEY = b"visit-kind-delegation-e2e-signing-key-v1"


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


async def _bookable_location(
    client: AsyncClient, world: StaffDelegationWorld, owner_delegation: UUID
) -> tuple[UUID, UUID]:
    """The owner (through the agent, under the owner's delegation) sets up one location."""

    org, party, agent = world.organization_id, world.business_party_id, world.agent_token
    client.headers["X-RE-Delegation-ID"] = str(owner_delegation)
    try:
        location_id = await create_location(
            client, token=agent, organization_id=org, authority_party_id=party
        )
        await set_location_hours(
            client,
            token=agent,
            organization_id=org,
            authority_party_id=party,
            location_id=location_id,
        )
        capability_id = await create_resource_capability(
            client, token=agent, organization_id=org, authority_party_id=party
        )
        _, version_id = await create_offering(
            client,
            token=agent,
            organization_id=org,
            authority_party_id=party,
            capability_id=capability_id,
        )
        for configure in (set_booking_policy, set_booking_terms):
            await configure(
                client,
                token=agent,
                organization_id=org,
                authority_party_id=party,
                offering_version_id=version_id,
            )
        await create_resource(
            client,
            token=agent,
            organization_id=org,
            authority_party_id=party,
            location_id=location_id,
            capability_id=capability_id,
        )
    finally:
        del client.headers["X-RE-Delegation-ID"]
    return location_id, version_id


def _delegated_audit(conn: PgConnection, reservation_id: str) -> list[tuple[Any, ...]]:
    return conn.execute(
        """
        SELECT actor_principal_id, correlation_data->>'delegation_id',
               correlation_data->>'delegator_principal_id', correlation_data->>'principal_kind'
          FROM request_engine.audit_records
         WHERE command_name = 'booking.change_reservation_visit_kind' AND aggregate_id = %s
        """,
        (UUID(reservation_id),),
    ).fetchall()


@pytest.mark.asyncio
async def test_the_assistant_corrects_the_kind_only_under_a_delegation_that_carries_it(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """Under the receptionist's delegation (which carries ``appointments.change_subject``)
    the business AGENT corrects the kind, and the audit names both the assistant and the
    receptionist, like ``change_subject``. A delegation without the capability, from the
    same receptionist or from a professional who never held it, changes nothing.
    """

    conn = e2e_admin_conn
    async with _native(e2e_session_factory, conn) as (client, world):
        org, agent = world.organization_id, world.agent_token
        owner_delegation = await delegation_id_for(
            client, world, token=world.owner_token, capabilities=OWNER_DELEGATED
        )
        location_id, version_id = await _bookable_location(client, world, owner_delegation)
        patient = await client.post(
            "/v1/parties",
            headers=headers(agent, org, ikey("patient"), delegation_id=owner_delegation),
            json={"display_name": "Luis Visitador"},
        )
        assert patient.status_code == 201, patient.text
        slots = await find_slots(
            client,
            token=world.owner_token,
            organization_id=org,
            offering_version_id=version_id,
            location_id=location_id,
        )
        assert slots
        booked = await client.post(
            "/v1/appointments",
            headers=headers(world.owner_token, org, ikey("book")),
            json={
                "option_id": slots[0]["option_id"],
                "subject_party_id": patient.json()["party_id"],
            },
        )
        assert booked.status_code == 201, booked.text
        rid, revision = booked.json()["id"], booked.json()["revision"]
        assert booked.json()["visit_kind"] == "patient"
        body = {"visit_kind": "medical_visitor", "expected_revision": revision}

        # Delegations WITHOUT the capability: the receptionist's own (holding it but not
        # handing it on) and the professional's (who never held it). Nothing changes.
        rec_without = await delegation_id_for(
            client,
            world,
            token=world.recepcion_token,
            capabilities=tuple(
                key for key in RECEPCION[:-2] if key != "appointments.change_subject"
            ),
        )
        pro = await delegation_id_for(
            client, world, token=world.profesional_token, capabilities=PROFESIONAL[:-2]
        )
        refusals = [
            await client.post(
                f"/v1/appointments/{rid}/visit-kind",
                headers=headers(agent, org, ikey("kind-refused"), delegation_id=delegation),
                json=body,
            )
            for delegation in (rec_without, pro)
        ]
        unchanged = _row(conn, rid)

        rec = await delegation_id_for(
            client, world, token=world.recepcion_token, capabilities=RECEPCION[:-2]
        )
        changed = await client.post(
            f"/v1/appointments/{rid}/visit-kind",
            headers=headers(agent, org, ikey("kind"), delegation_id=rec),
            json={**body, "reason": "Es el visitador del laboratorio"},
        )
    for refused in refusals:
        assert refused.status_code == 403, refused.text
        assert refused.json()["error"]["code"] == "capability_required"
    assert unchanged[:2] == ("patient", revision)

    assert changed.status_code == 200, changed.text
    assert changed.json()["visit_kind"] == "medical_visitor"
    assert changed.json()["revision"] == revision + 1
    after = _row(conn, rid)
    assert after[:2] == ("medical_visitor", revision + 1)
    assert after[2:] == unchanged[2:]
    # One audit record, the delegated one: the assistant acted, the receptionist decided.
    assert _delegated_audit(conn, rid) == [
        (world.agent_id, str(rec), str(world.recepcion_id), "agent")
    ]
