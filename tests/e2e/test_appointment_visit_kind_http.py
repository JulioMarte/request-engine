"""An appointment booked for a visitador médico (owner 2026-11-20, migration 0057).

The desk books a visitor with the same flow as a patient, marked ``visit_kind:
medical_visitor``. Every staff read shows the mark; a patient channel (attested inbound
contact) can never set it; checked in, the visit becomes a ``visitor`` turn that follows
the doctor's ``visitor_slot`` rule.

Plausible defects: the mark lost in one of the reads (book answer, status, calendar, day
board); the default flipped; a patient channel marking itself a visitor (and a reservation
created anyway); the checked-in visitor kept in the appointment tier (called before the
patients waiting) or a normal appointment turned into a visitor.

Execution boundary: owner HTTP operations on the real runtime and PostgreSQL 18. Oracles:
authoritative ``reservations`` and ``queue_entry_priorities`` rows read with the admin
connection, and the order ``call-next`` follows.
"""

from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient

from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext

from .f3_acceptance_assertions import acceptance_actor, seed_walk_in_subject
from .front_desk_recall_support import day_params
from .operational_support import PgConnection
from .reservation_day_support import move_reservation_to_later_today
from .tenant_sandbox import TenantSandbox, auth, client_with_actors, first_slot, seed_tenant_sandbox

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.contract]


def _desk(sandbox: TenantSandbox) -> ActorContext:
    base = acceptance_actor(sandbox)
    return ActorContext(
        base.organization_id,
        base.principal_id,
        base.capabilities
        | {
            "appointments.day_board",
            "channels.attest_inbound_contact",
            "queue.read_configuration",
            "queue.configure_policy",
        },
    )


async def _book(
    client: AsyncClient,
    sandbox: TenantSandbox,
    party_id: UUID,
    body: dict[str, Any],
    *,
    inbound: str | None = None,
) -> Any:
    slot = await first_slot(client, sandbox)
    headers = auth(sandbox, idempotency_key=f"book-{uuid4().hex}")
    if inbound is not None:
        headers["X-RE-Inbound-Contact"] = inbound
    return await client.post(
        "/v1/appointments",
        json={"option_id": slot["option_id"], "subject_party_id": str(party_id), **body},
        headers=headers,
    )


def _stored_kind(conn: PgConnection, reservation_id: str) -> str:
    row = conn.execute(
        "SELECT visit_kind FROM request_engine.reservations WHERE id = %s", (reservation_id,)
    ).fetchone()
    assert row is not None
    return cast(str, row[0])


@pytest.mark.asyncio
async def test_a_visitor_appointment_is_marked_in_every_read_and_only_staff_marks_it(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    clinic = seed_tenant_sandbox(e2e_admin_conn, "visit-kind")
    async with client_with_actors(e2e_session_factory, {clinic.token: _desk(clinic)}) as client:
        visitor = await _book(client, clinic, clinic.party_id, {"visit_kind": "medical_visitor"})
        assert visitor.status_code == 201, visitor.text
        reservation_id = visitor.json()["id"]
        assert visitor.json()["visit_kind"] == "medical_visitor"
        status = await client.get(f"/v1/appointments/{reservation_id}", headers=auth(clinic))
        assert status.status_code == 200, status.text
        assert status.json()["visit_kind"] == "medical_visitor"

        patient_party = seed_walk_in_subject(e2e_admin_conn, clinic)
        patient = await _book(client, clinic, patient_party, {})
        assert patient.status_code == 201, patient.text
        assert patient.json()["visit_kind"] == "patient"
        board = await client.get(
            "/v1/appointments/day-board", params=day_params(clinic), headers=auth(clinic)
        )
        assert board.status_code == 200, board.text
        calendar = await client.get(
            "/v1/appointments/calendar", params=day_params(clinic), headers=auth(clinic)
        )
        assert calendar.status_code == 200, calendar.text

        # A patient channel never marks itself a visitor: 422 and nothing booked.
        before = e2e_admin_conn.execute(
            "SELECT count(*) FROM request_engine.reservations WHERE organization_id = %s",
            (clinic.organization_id,),
        ).fetchone()
        refused = await _book(
            client,
            clinic,
            clinic.party_id,
            {"visit_kind": "medical_visitor"},
            inbound="whatsapp:+18095550123",
        )
        after = e2e_admin_conn.execute(
            "SELECT count(*) FROM request_engine.reservations WHERE organization_id = %s",
            (clinic.organization_id,),
        ).fetchone()
    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["code"] == "visit_kind_not_allowed"
    assert before == after
    kinds = {row["reservation_id"]: row["visit_kind"] for row in board.json()} | {
        "calendar:" + row["reservation_id"]: row["visit_kind"] for row in calendar.json()["items"]
    }
    assert kinds[reservation_id] == "medical_visitor"
    assert kinds["calendar:" + reservation_id] == "medical_visitor"
    assert kinds[patient.json()["id"]] == "patient"
    assert _stored_kind(e2e_admin_conn, reservation_id) == "medical_visitor"
    assert _stored_kind(e2e_admin_conn, patient.json()["id"]) == "patient"


@pytest.mark.asyncio
async def test_a_checked_in_visitor_follows_the_doctors_rule_not_the_appointment_tier(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    clinic = seed_tenant_sandbox(e2e_admin_conn, "visit-kind-queue")
    async with client_with_actors(e2e_session_factory, {clinic.token: _desk(clinic)}) as client:
        policy = await client.get(f"/v1/queues/{clinic.queue_id}/policy", headers=auth(clinic))
        assert policy.status_code == 200, policy.text
        editable = {k: v for k, v in policy.json().items() if k not in {"queue_id", "revision"}}
        put = await client.put(
            f"/v1/queues/{clinic.queue_id}/policy",
            json={**editable, "visitor_slot": "end", "expected_revision": 0},
            headers=auth(clinic, idempotency_key=f"policy-{uuid4().hex}"),
        )
        assert put.status_code == 200, put.text

        # The visitor arrives FIRST with the appointment the desk booked for them, then two
        # walk-in patients. By arrival the visitor would be called first; the doctor's rule
        # («al final») must put them after the patients.
        ids: dict[str, str] = {}
        visit = await _book(client, clinic, clinic.party_id, {"visit_kind": "medical_visitor"})
        assert visit.status_code == 201, visit.text
        # The visit is later today (the queue admits an appointment only on its own day).
        move_reservation_to_later_today(e2e_admin_conn, visit.json()["id"])
        checked = await client.post(
            f"/v1/queues/{clinic.queue_id}/check-in",
            json={"subject_party_id": str(clinic.party_id), "reservation_id": visit.json()["id"]},
            headers=auth(clinic, idempotency_key=f"check-in-{uuid4().hex}"),
        )
        assert checked.status_code == 201, checked.text
        ids["visitador"] = checked.json()["id"]
        for index in range(2):
            party = seed_walk_in_subject(e2e_admin_conn, clinic)
            entry = await client.post(
                f"/v1/queues/{clinic.queue_id}/check-in",
                json={"subject_party_id": str(party)},
                headers=auth(clinic, idempotency_key=f"walk-{uuid4().hex}"),
            )
            assert entry.status_code == 201, entry.text
            ids[f"p{index + 1}"] = entry.json()["id"]
        called: list[str] = []
        for _ in range(3):
            response = await client.post(
                f"/v1/queues/{clinic.queue_id}/call-next",
                headers=auth(clinic, idempotency_key=f"call-{uuid4().hex}"),
            )
            assert response.status_code == 200, response.text
            called.append(response.json()["id"])
    priorities = e2e_admin_conn.execute(
        "SELECT priority FROM request_engine.queue_entry_priorities WHERE queue_entry_id = %s",
        (ids["visitador"],),
    ).fetchall()
    assert [row[0] for row in priorities] == ["visitor"]
    # The visitor came first, yet the doctor receives visitors at the end.
    assert called == [ids["p1"], ids["p2"], ids["visitador"]]
