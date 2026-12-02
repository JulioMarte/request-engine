"""Waitlist, attendance answers and the owner's communication counts (E9-E11).

Protected guarantees: INV-HOLDER-WAITLIST-AUTHORITY-001, INV-HOLDER-RESERVATIONS-001
(attendance answer through the holder header), INV-COMMUNICATION-SUMMARY-001.

Plausible defects that must turn this red: a waitlist command still requiring
``waitlist.subject_override`` for the proven holder, or another number managing the
holder's entry; ``waitlist_list_mine`` showing somebody else's entries or working
without the header; the attendance answer accepted from a number that neither holds
nor booked the appointment; the agent-facing commands left without a risk class (an
AGENT policy then refuses them); the summary counting another tenant or the wrong
period, or mixing purposes or delivery outcomes.

Execution boundary: the real application over ASGI with the least-privilege runtime
role on PostgreSQL 18. Preconditions (tenant, Parties, contact points, and for the
summary the communication rows a worker would have produced) use the admin
connection; outcomes are read back from authoritative rows.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.capabilities import capability_definition
from request_engine.platform.security.context import ActorContext, PrincipalKind
from request_engine.platform.security.operation_risk import (
    OperationRiskClass,
    agent_risk_permitted,
)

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

JUAN, OTHER = "+18095550101", "+18095550909"
DAY = datetime(2030, 1, 7, 13, 0, tzinfo=UTC)
AGENT = frozenset(
    {
        "appointments.find_slots",
        "appointments.book",
        "appointments.confirm_attendance",
        "waitlist.join",
        "waitlist.leave",
        "waitlist.read_own",
        "channels.attest_inbound_contact",
    }
)


def _id(conn: PgConnection, sql: str, params: tuple[object, ...]) -> UUID:
    row = conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
    assert row is not None
    return cast(UUID, row[0])


def _world(conn: PgConnection, sandbox: TenantSandbox) -> tuple[UUID, UUID, dict[str, Any]]:
    org = sandbox.organization_id
    agent_id = _id(
        conn,
        "INSERT INTO request_engine.principals (organization_id, principal_kind, "
        "external_subject) VALUES (%s, 'agent', %s) RETURNING id",
        (org, f"waitlist-{uuid4().hex}"),
    )
    juan = _id(
        conn,
        "INSERT INTO request_engine.parties (organization_id, party_kind, display_name) "
        "VALUES (%s, 'person', 'Juan') RETURNING id",
        (org,),
    )
    conn.execute(
        "INSERT INTO request_engine.party_contact_points (organization_id, party_id, channel, "
        "normalized_value, verified, source_kind) VALUES (%s, %s, 'whatsapp', %s, true, "
        "'operator')",
        (org, juan, JUAN),
    )
    actors = {
        "agent": ActorContext(
            organization_id=org,
            principal_id=agent_id,
            capabilities=AGENT,
            principal_kind=PrincipalKind.AGENT,
        ),
        "owner": ActorContext(
            organization_id=org,
            principal_id=agent_id,
            capabilities=frozenset({"communications.read_summary"}),
            principal_kind=PrincipalKind.HUMAN,
        ),
    }
    return agent_id, juan, actors


def _h(contact: str | None, token: str = "agent", key: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if contact is not None:
        headers["X-RE-Inbound-Contact"] = f"whatsapp:{contact}"
    if key:
        headers["Idempotency-Key"] = uuid4().hex
    return headers


def test_agent_facing_commands_have_a_risk_class_the_default_agent_ceiling_permits() -> None:
    expected = {
        "waitlist.join": OperationRiskClass.REVERSIBLE_WRITE,
        "waitlist.leave": OperationRiskClass.REVERSIBLE_WRITE,
        "waitlist.accept_offer": OperationRiskClass.EXTERNAL_COMMITMENT,
        "waitlist.decline_offer": OperationRiskClass.REVERSIBLE_WRITE,
        "appointments.confirm_attendance": OperationRiskClass.LOW_IMPACT_WRITE,
        "waitlist.read_own": OperationRiskClass.READ,
    }
    for key, risk in expected.items():
        definition = capability_definition(key)
        assert definition is not None and definition.effective_risk_class is risk, key
        assert agent_risk_permitted(risk, OperationRiskClass.EXTERNAL_COMMITMENT), key


@pytest.mark.asyncio
async def test_holder_manages_waitlist_and_answers_attendance_from_own_number(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox = seed_tenant_sandbox(e2e_admin_conn, "holder-waitlist")
    _, juan, actors = _world(e2e_admin_conn, sandbox)
    async with client_with_actors(e2e_session_factory, actors) as client:
        assert (await client.get("/v1/waitlist/mine", headers=_h(None))).status_code == 400
        joined = await client.post(
            "/v1/waitlist",
            json={"offering_id": str(sandbox.offering_id), "subject_party_id": str(juan)},
            headers=_h(JUAN, key=True),
        )
        assert joined.status_code == 201, joined.text
        entry = joined.json()
        audit = e2e_admin_conn.execute(
            "SELECT details FROM request_engine.audit_records WHERE aggregate_id = %s "
            "ORDER BY created_at LIMIT 1",
            (UUID(entry["id"]),),
        ).fetchone()
        assert audit is not None and "holder_contact" in json.dumps(audit[0])

        mine = (await client.get("/v1/waitlist/mine", headers=_h(JUAN))).json()
        assert [(m["waitlist_entry_id"], m["subject_display_name"], m["offers"]) for m in mine] == [
            (entry["id"], "Juan", [])
        ]
        assert (await client.get("/v1/waitlist/mine", headers=_h(OTHER))).json() == []

        foreign_leave = await client.post(
            f"/v1/waitlist/{entry['id']}/leave",
            json={"expected_revision": mine[0]["expected_revision"]},
            headers=_h(OTHER, key=True),
        )
        assert foreign_leave.status_code == 403, foreign_leave.text
        left = await client.post(
            f"/v1/waitlist/{entry['id']}/leave",
            json={"expected_revision": mine[0]["expected_revision"]},
            headers=_h(JUAN, key=True),
        )
        assert left.status_code == 200, left.text
        assert (await client.get("/v1/waitlist/mine", headers=_h(JUAN))).json() == []

        # E10: the holder answers the attendance request from his own number.
        slots = (
            await client.get(
                "/v1/appointments/slots",
                params={
                    "offering_version_id": str(sandbox.offering_version_id),
                    "location_id": str(sandbox.location_id),
                    "window_start": DAY.isoformat(),
                    "window_end": (DAY + timedelta(hours=3)).isoformat(),
                },
                headers=_h(None),
            )
        ).json()
        booked = await client.post(
            "/v1/appointments",
            json={"option_id": slots[0]["option_id"], "subject_party_id": str(juan)},
            headers=_h(JUAN, key=True),
        )
        assert booked.status_code in (200, 201), booked.text
        reservation = booked.json()
        foreign = await client.post(
            f"/v1/appointments/{reservation['id']}/attendance",
            json={"response": "accepted", "expected_revision": reservation["revision"]},
            headers=_h(OTHER, key=True),
        )
        assert foreign.status_code == 403, foreign.text
        answered = await client.post(
            f"/v1/appointments/{reservation['id']}/attendance",
            json={"response": "accepted", "expected_revision": reservation["revision"]},
            headers=_h(JUAN, key=True),
        )
        assert answered.status_code == 200, answered.text
        assert answered.json()["response_status"] == "accepted"


@pytest.mark.asyncio
async def test_owner_summary_counts_this_tenant_period_by_purpose_and_outcome(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox = seed_tenant_sandbox(e2e_admin_conn, "summary")
    other = seed_tenant_sandbox(e2e_admin_conn, "summary-other")
    _, juan, actors = _world(e2e_admin_conn, sandbox)

    def task(org: UUID, party: UUID, purpose: str, status: str, when: datetime) -> UUID:
        return _id(
            e2e_admin_conn,
            "INSERT INTO request_engine.communication_tasks (organization_id, "
            "recipient_party_id, purpose, channel_policy, template_key, template_version, "
            "render_context, dedupe_key, not_before, expires_at, status) VALUES "
            "(%s, %s, %s, '{\"channels\": [\"whatsapp\"]}'::jsonb, %s, 1, '{}'::jsonb, %s, %s, "
            "%s, %s) RETURNING id",
            (org, party, purpose, purpose, uuid4().hex, when, when + timedelta(days=1), status),
        )

    def delivery(org: UUID, task_id: UUID, attempt: int, status: str) -> None:
        e2e_admin_conn.execute(
            "INSERT INTO request_engine.communication_deliveries (organization_id, "
            "communication_task_id, attempt_no, channel, provider_key, "
            "provider_idempotency_key, status) VALUES (%s, %s, %s, 'whatsapp', 'webhook', %s, %s)",
            (org, task_id, attempt, uuid4().hex, status),
        )

    in_window = datetime(2030, 1, 10, 12, 0, tzinfo=UTC)
    reminder_ok = task(
        sandbox.organization_id, juan, "appointment_reminder", "completed", in_window
    )
    delivery(sandbox.organization_id, reminder_ok, 1, "failed")
    delivery(sandbox.organization_id, reminder_ok, 2, "delivered")
    task(sandbox.organization_id, juan, "appointment_reminder", "pending", in_window)
    failed = task(
        sandbox.organization_id, juan, "attendance_confirmation_request", "failed", in_window
    )
    delivery(sandbox.organization_id, failed, 1, "failed")
    # Outside the period, and another tenant: never counted.
    task(
        sandbox.organization_id,
        juan,
        "appointment_reminder",
        "completed",
        in_window + timedelta(days=40),
    )
    task(other.organization_id, other.party_id, "appointment_reminder", "completed", in_window)

    async with client_with_actors(e2e_session_factory, actors) as client:
        params = {
            "window_start": datetime(2030, 1, 1, tzinfo=UTC).isoformat(),
            "window_end": datetime(2030, 2, 1, tzinfo=UTC).isoformat(),
        }
        response = await client.get(
            "/v1/communications/summary", params=params, headers=_h(None, "owner")
        )
        assert response.status_code == 200, response.text
        assert response.json()["purposes"] == [
            {
                "purpose": "appointment_reminder",
                "total": 2,
                "by_task_status": {"completed": 1, "pending": 1},
                "by_delivery_status": {"delivered": 1, "not_attempted": 1},
            },
            {
                "purpose": "attendance_confirmation_request",
                "total": 1,
                "by_task_status": {"failed": 1},
                "by_delivery_status": {"failed": 1},
            },
        ]
        too_wide = await client.get(
            "/v1/communications/summary",
            params={**params, "window_end": datetime(2030, 6, 1, tzinfo=UTC).isoformat()},
            headers=_h(None, "owner"),
        )
        assert too_wide.status_code == 422, too_wide.text
        denied = await client.get(
            "/v1/communications/summary", params=params, headers=_h(None, "agent")
        )
        assert denied.status_code == 403, denied.text
