"""Recurring charge plans end to end (N6, INV-RECEIVABLE-PLAN-001).

Protected guarantee: a plan (RRULE subset) generates exactly one ordinary receivable per
period due within the look-ahead (45 days of the business's local today), each with its
payment-reminder occurrence; a replayed command or a re-run generation adds nothing;
pause stops generation (periods missed while paused are not billed on resume) and resume
restarts it; cancel stops generation for good and, when asked, cancels the plan's pending
receivables and their reminders; the billing integration reports a plan by its own
reference (customer resolution like receivables; rrule/start cannot change); staff act
with receivables.manage (the agent only under a staff delegation) and the assistant's
standing authority cannot create one.

Plausible defects: two receivables for one period; a period with no reminder plan; a
paused plan still billing; resume back-billing the paused periods; cancel leaving
reminders of cancelled receivables; an integration silently rescheduling a plan; the
assistant charging a client on its standing authority. Owner, staff, agent and
integration act through the real native HTTP stack; the generation action runs the real
handler (SQL stands in for the clock and the claim loop only).
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient, Response
from psycopg import Connection

from request_engine.entrypoints.http.app import create_native_app
from request_engine.modules.communications.adapters.db.notification_scheduler import (
    PostgresNotificationScheduler,
)
from request_engine.modules.communications.adapters.db.preference_store import (
    PostgresCommunicationPreferences,
)
from request_engine.modules.receivables.adapters.db.receivable_plans import (
    PostgresReceivablePlans,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.scheduling.postgres import ScheduledActionLease

from .staff_delegation_support import (
    RECEPCION,
    build_staff_delegation_world,
    delegation_id_for,
    headers,
    ikey,
    native_authority,
    replace_staff_authority,
)
from .test_receivables_http import billing_integration, holder_agent, seeded_patient

PgConnection = Connection[Any]
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.postgres,
    pytest.mark.invariant,
    pytest.mark.security,
    pytest.mark.contract,
]
_SIGNING_KEY = b"receivable-plans-e2e-signing-key-v1-012345"
_ZONE = ZoneInfo("America/Santo_Domingo")


def _code(response: Response) -> str:
    return cast(str, response.json()["error"]["code"])


def _today() -> date:
    return datetime.now(_ZONE).date()


def _plan_receivables(conn: PgConnection, plan_id: str) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT r.due_date, r.status, r.amount, r.external_ref, "
            "(SELECT o.status FROM request_engine.notification_occurrences o "
            " WHERE o.source_kind = 'Receivable' AND o.source_id = r.id "
            " ORDER BY o.created_at DESC LIMIT 1) "
            "FROM request_engine.receivables r WHERE r.plan_id = %s ORDER BY r.due_date",
            (UUID(plan_id),),
        ).fetchall()
    ]


def _pending_generation(conn: PgConnection, plan_id: str) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT id, execute_at FROM request_engine.scheduled_actions "
            "WHERE owner_module = 'receivables' AND subject_kind = 'ReceivablePlan' "
            "AND subject_id = %s AND status = 'pending'",
            (UUID(plan_id),),
        ).fetchall()
    ]


def _lease(conn: PgConnection, action_id: UUID) -> ScheduledActionLease:
    claim = uuid4()
    row = conn.execute(
        "UPDATE request_engine.scheduled_actions SET status = 'leased', claim_token = %s, "
        "lease_until = clock_timestamp() + interval '5 minutes', attempt_count = 1 "
        "WHERE id = %s RETURNING organization_id, subject_id, payload",
        (claim, action_id),
    ).fetchone()
    assert row is not None
    return ScheduledActionLease(
        id=action_id,
        organization_id=row[0],
        claim_token=claim,
        owner_module="receivables",
        action_type="plan.generate",
        action_version=1,
        subject_kind="ReceivablePlan",
        subject_id=row[1],
        payload=cast(dict[str, object], row[2]),
        attempt_count=1,
        lease_until=datetime.now(UTC) + timedelta(minutes=5),
    )


@pytest.mark.asyncio
async def test_a_plan_generates_one_reminded_receivable_per_period(  # noqa: PLR0915
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    conn = e2e_admin_conn
    authority_id = native_authority(conn)
    app = create_native_app(
        session_factory=e2e_session_factory,
        native_identity_authority_id=authority_id,
        appointment_option_signing_key=_SIGNING_KEY,
    )
    worker = PostgresReceivablePlans(
        e2e_session_factory, PostgresNotificationScheduler(), PostgresCommunicationPreferences()
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        world = await build_staff_delegation_world(
            client,
            conn,
            e2e_session_factory,
            authority_id=authority_id,
            policy="tenant-controller-v20",
        )
        org, owner = world.organization_id, world.owner_token
        ana = seeded_patient(conn, org, world.owner_id, "Ana Pérez", "+18095550401")
        await holder_agent(client, conn, world)

        # Weekly gym membership from today: the periods within 45 days exist at once.
        start = _today()
        body = {
            "party_id": str(ana),
            "amount": "1200.00",
            "currency": "DOP",
            "concept": "Membresía del gimnasio",
            "rrule": "FREQ=WEEKLY;COUNT=10",
            "start_date": start.isoformat(),
        }
        key = ikey("plan")
        created = await client.post(
            "/v1/receivables/plans", headers=headers(owner, org, key), json=body
        )
        assert created.status_code == 201, created.text
        plan = created.json()
        assert (plan["status"], plan["rrule"], plan["revision"]) == (
            "active",
            "FREQ=WEEKLY;COUNT=10",
            1,
        )
        # Independent oracle: weeks 0..6 fall within today + 45 days (7 periods).
        expected = [start + timedelta(weeks=k) for k in range(7)]
        generated = _plan_receivables(conn, plan["plan_id"])
        assert [row[0] for row in generated] == expected
        assert all(row[1] == "pending" and row[4] == "active" for row in generated)
        assert {row[3] for row in generated} == {
            f"plan:{plan['plan_id']}:{day.strftime('%Y%m%d')}" for day in expected
        }
        assert plan["generated_through"] == expected[-1].isoformat()
        assert plan["next_occurrence"] == (start + timedelta(weeks=7)).isoformat()
        replay = await client.post(
            "/v1/receivables/plans", headers=headers(owner, org, key), json=body
        )
        assert replay.json()["plan_id"] == plan["plan_id"]
        assert len(_plan_receivables(conn, plan["plan_id"])) == 7

        # The next generation is scheduled 45 days before the next period; when it runs
        # (twice: a retried lease) it adds exactly the new periods.
        ((action_id, execute_at),) = _pending_generation(conn, plan["plan_id"])
        next_local = datetime.combine(
            start + timedelta(weeks=7) - timedelta(days=45), datetime.min.time(), tzinfo=_ZONE
        )
        assert execute_at >= next_local.astimezone(UTC) - timedelta(seconds=1)
        await worker.handle(_lease(conn, cast(UUID, action_id)))
        assert len(_plan_receivables(conn, plan["plan_id"])) == 7  # not yet in the window
        # A week later the 8th period (day 49) enters the window: a worker whose
        # look-ahead reaches it stands in for the clock moving on.
        later = PostgresReceivablePlans(
            e2e_session_factory,
            PostgresNotificationScheduler(),
            PostgresCommunicationPreferences(),
            lookahead_days=52,
        )
        for _ in range(2):  # the run, then a retried lease of the same action
            await later.handle(_lease(conn, cast(UUID, action_id)))
            assert [row[0] for row in _plan_receivables(conn, plan["plan_id"])] == [
                start + timedelta(weeks=k) for k in range(8)
            ]

        # The assistant on its standing authority cannot charge anyone.
        bare = await client.post(
            "/v1/receivables/plans",
            headers=headers(world.agent_token, org, ikey("bare")),
            json={**body, "concept": "Otro"},
        )
        assert bare.status_code == 403, bare.text

        # The receptionist pauses it through the assistant under her delegation.
        await replace_staff_authority(
            client,
            conn,
            owner=owner,
            organization_id=org,
            membership_id=world.recepcion_membership_id,
            principal_id=world.recepcion_id,
            capabilities=(*RECEPCION, "receivables.read", "receivables.manage"),
        )
        delegation = await delegation_id_for(
            client,
            world,
            token=world.recepcion_token,
            capabilities=("receivables.read", "receivables.manage"),
        )
        current = await client.get(
            f"/v1/receivables/plans/{plan['plan_id']}",
            headers=headers(world.agent_token, org, delegation_id=delegation),
        )
        assert current.status_code == 200, current.text
        paused = await client.post(
            f"/v1/receivables/plans/{plan['plan_id']}/pause",
            headers=headers(world.agent_token, org, ikey("pause"), delegation_id=delegation),
            json={"expected_revision": current.json()["revision"]},
        )
        assert paused.status_code == 200, paused.text
        assert paused.json()["status"] == "paused"
        assert _pending_generation(conn, plan["plan_id"]) == []
        stale = await client.post(
            f"/v1/receivables/plans/{plan['plan_id']}/resume",
            headers=headers(owner, org, ikey("stale")),
            json={"expected_revision": current.json()["revision"]},
        )
        assert (stale.status_code, _code(stale)) == (409, "receivable_plan_revision_conflict")
        twice = await client.post(
            f"/v1/receivables/plans/{plan['plan_id']}/pause",
            headers=headers(owner, org, ikey("pause2")),
            json={"expected_revision": paused.json()["revision"]},
        )
        assert (twice.status_code, _code(twice)) == (409, "receivable_plan_state_conflict")
        resumed = await client.post(
            f"/v1/receivables/plans/{plan['plan_id']}/resume",
            headers=headers(owner, org, ikey("resume")),
            json={"expected_revision": paused.json()["revision"]},
        )
        assert resumed.status_code == 200 and resumed.json()["status"] == "active"
        assert len(_pending_generation(conn, plan["plan_id"])) == 1

        # Cancel with its pending receivables: their reminders stop too.
        cancelled = await client.post(
            f"/v1/receivables/plans/{plan['plan_id']}/cancel",
            headers=headers(owner, org, ikey("cancel")),
            json={"expected_revision": resumed.json()["revision"], "cancel_pending": True},
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        assert cancelled.json()["next_occurrence"] is None
        rows = _plan_receivables(conn, plan["plan_id"])
        assert {row[1] for row in rows} == {"cancelled"}
        assert {row[4] for row in rows} == {"stopped"}
        assert _pending_generation(conn, plan["plan_id"]) == []
        listed = await client.get(
            "/v1/receivables/plans",
            headers=headers(owner, org),
            params={"party_id": str(ana), "status": "cancelled"},
        )
        assert [item["plan_id"] for item in listed.json()["items"]] == [plan["plan_id"]]

        # The billing integration reports a monthly plan by its own reference.
        billing = await billing_integration(client, conn, world)
        monthly = {
            "customer": {"phone": "+1 809-555-0401"},
            "amount": "3500.00",
            "currency": "DOP",
            "concept": "Mensualidad colegio",
            "rrule": "FREQ=MONTHLY;BYMONTHDAY=31;COUNT=10",
            "start_date": (start + timedelta(days=1)).isoformat(),
        }
        put = await client.put(
            "/v1/receivables/plans/by-ref/COLEGIO-2027-ANA",
            headers=headers(billing, org, ikey("ingest")),
            json=monthly,
        )
        assert put.status_code == 201, put.text
        assert (put.json()["party_id"], put.json()["resolution"]) == (str(ana), "phone")
        assert put.headers["X-RE-Plan-Changed"] == "true"
        again = await client.put(
            "/v1/receivables/plans/by-ref/COLEGIO-2027-ANA",
            headers=headers(billing, org, ikey("ingest2")),
            json=monthly,
        )
        assert again.status_code == 200 and again.headers["X-RE-Plan-Changed"] == "false"
        moved = await client.put(
            "/v1/receivables/plans/by-ref/COLEGIO-2027-ANA",
            headers=headers(billing, org, ikey("ingest3")),
            json={**monthly, "rrule": "FREQ=MONTHLY;BYMONTHDAY=15"},
        )
        assert (moved.status_code, _code(moved)) == (409, "receivable_plan_schedule_immutable")
        bad = await client.post(
            "/v1/receivables/plans",
            headers=headers(owner, org, ikey("bad")),
            json={**body, "rrule": "FREQ=DAILY"},
        )
        assert (bad.status_code, _code(bad)) == (422, "receivable_invalid")
        missing = await client.get(f"/v1/receivables/plans/{uuid4()}", headers=headers(owner, org))
        assert (missing.status_code, _code(missing)) == (404, "receivable_plan_not_found")
