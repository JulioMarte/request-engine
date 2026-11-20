"""The owner's rough minutes per patient and the visitadores médicos (2026-11-17).

Protected guarantees: the turn policy stores what the owner said in the guided setup
(«más o menos 20 minutos por paciente», «recibo visitadores, unos 5 minutos») and an older
client that PUTs the policy without those fields never erases them; the estimator starts
from the owner's minutes (×1.15 changeover, like a configured duration) instead of the
general average; the «ya casi» lead defaults to one hour; the owner metrics count the
visitors called and the minutes each took until the next call.

Plausible defects that must turn this red: a PUT without the new fields resetting them to
null/true; the estimator still using the 15-minute general average (pace 15.0) or the
service duration while the owner's figure exists; the lead still 45; a visitor not counted,
a patient counted as a visitor, or the visitor's minutes measured to the wrong call.

Execution boundary: the real application over ASGI with the runtime role on PostgreSQL 18.
Preconditions (tenant, parties, call instants) use the admin connection; outcomes are read
back over HTTP from the authoritative rows.
"""

from datetime import timedelta
from typing import Any, cast

import pytest

from request_engine.platform.db.session import SessionFactory

from .operational_support import PgConnection
from .tenant_sandbox import client_with_actors as client_for
from .test_queue_order_facts_http import check_in
from .test_queue_sessions_days_http import desk, queue_today, world
from .test_queue_turns_http import JUAN, call_next_turn, mine_tickets, remote_join, turn_party

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.contract]


def _editable(policy: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in policy.items() if k not in {"queue_id", "revision"}}


@pytest.mark.asyncio
async def test_owner_minutes_and_visitors_are_kept_and_drive_the_estimate(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = world(e2e_admin_conn, "queue-visit-minutes")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    walk_ins = [turn_party(e2e_admin_conn, org, f"Sala {i}", None) for i in range(3)]
    async with client_for(e2e_session_factory, actors) as client:
        defaults = (await client.get(f"/v1/queues/{queue}/policy", headers=desk(False))).json()
        assert (
            defaults["minutes_per_patient"],
            defaults["receives_visitors"],
            defaults["visitor_minutes"],
            defaults["approaching_lead_minutes"],
            defaults["visitor_slot"],
        ) == (None, True, None, 60, "between")

        said = await client.put(
            f"/v1/queues/{queue}/policy",
            json={
                **_editable(defaults),
                "minutes_per_patient": 20,
                "receives_visitors": False,
                "visitor_minutes": 5,
                "visitor_slot": "end",
                "expected_revision": 0,
            },
            headers=desk(),
        )
        assert said.status_code == 200, said.text

        # An older client (the panel before this change) sends only the fields it knows.
        older = {
            k: v
            for k, v in _editable(said.json()).items()
            if k
            not in {"minutes_per_patient", "receives_visitors", "visitor_minutes", "visitor_slot"}
        }
        kept = await client.put(
            f"/v1/queues/{queue}/policy",
            json={**older, "daily_cap": 30, "expected_revision": said.json()["revision"]},
            headers=desk(),
        )
        assert kept.status_code == 200, kept.text
        stored = (await client.get(f"/v1/queues/{queue}/policy", headers=desk(False))).json()
        assert (
            stored["daily_cap"],
            stored["minutes_per_patient"],
            stored["receives_visitors"],
            stored["visitor_minutes"],
            stored["visitor_slot"],
        ) == (30, 20, False, 5, "end")

        for party in walk_ins:
            await check_in(client, queue, party)
        await remote_join(client, queue, juan, JUAN)
        ticket = next(iter(await mine_tickets(client, JUAN)))
    estimate = ticket["estimate"]
    # 20 minutes said by the owner × 1.15 changeover, no calls of its own yet.
    assert (estimate["basis"], estimate["pace_minutes"]) == ("configured_duration", 23.0)
    assert ticket["approaching_lead_minutes"] == 60


@pytest.mark.asyncio
async def test_metrics_count_visitors_and_the_minutes_until_the_next_call(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = world(e2e_admin_conn, "queue-visitor-metrics")
    org, queue = sandbox.organization_id, sandbox.queue_id
    names = ("p1", "p2", "p3", "visitador", "p4")
    parties = {name: turn_party(e2e_admin_conn, org, name, None) for name in names}
    async with client_for(e2e_session_factory, actors) as client:
        ids: dict[str, str] = {}
        for name, party in parties.items():
            kind = "visitor" if name == "visitador" else None
            ids[name] = (await check_in(client, queue, party, kind))["id"]
        called = [cast(dict[str, Any], await call_next_turn(client, queue))["id"] for _ in names]
        assert called == [ids[n] for n in ("p1", "p2", "p3", "visitador", "p4")]
        # The desk called them seconds apart; place the calls 12 minutes apart and the
        # visitor's 7 minutes before p4 (the oracle: 7.0 minutes, one visitor).
        start = e2e_admin_conn.execute("SELECT clock_timestamp() - interval '2 hours'").fetchone()
        assert start is not None
        offsets = {"p1": 0, "p2": 12, "p3": 24, "visitador": 36, "p4": 43}
        for name, minutes in offsets.items():
            e2e_admin_conn.execute(
                "UPDATE request_engine.queue_entries SET called_at = %s "
                "WHERE organization_id = %s AND id = %s",
                (start[0] + timedelta(minutes=minutes), org, ids[name]),
            )
        today = queue_today(e2e_admin_conn, org, queue)
        metrics = await client.get(
            f"/v1/queues/{queue}/metrics",
            params={"from_date": today.isoformat(), "to_date": today.isoformat()},
            headers=desk(False),
        )
    assert metrics.status_code == 200, metrics.text
    (day,) = metrics.json()["days"]
    assert (day["called"], day["visitors_called"], day["visitor_minutes"]) == (5, 1, 7.0)


@pytest.mark.asyncio
async def test_owner_slot_start_calls_the_waiting_visitor_before_the_patients(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    # Owner 2026-11-17: «recibe a los visitadores al empezar». Without the slot the visitor
    # would wait for 3 patients (the default spacing); with it, the desk calls it first.
    sandbox, actors = world(e2e_admin_conn, "queue-visitor-slot")
    org, queue = sandbox.organization_id, sandbox.queue_id
    names = ("p1", "p2", "visitador")
    parties = {name: turn_party(e2e_admin_conn, org, name, None) for name in names}
    async with client_for(e2e_session_factory, actors) as client:
        policy = (await client.get(f"/v1/queues/{queue}/policy", headers=desk(False))).json()
        put = await client.put(
            f"/v1/queues/{queue}/policy",
            json={**_editable(policy), "visitor_slot": "start", "expected_revision": 0},
            headers=desk(),
        )
        assert put.status_code == 200, put.text
        ids: dict[str, str] = {}
        for name, party in parties.items():
            kind = "visitor" if name == "visitador" else None
            ids[name] = (await check_in(client, queue, party, kind))["id"]
        called = [cast(dict[str, Any], await call_next_turn(client, queue))["id"] for _ in names]
    assert called == [ids[n] for n in ("visitador", "p1", "p2")]
