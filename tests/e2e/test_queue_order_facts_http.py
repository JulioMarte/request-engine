"""Queue order facts (F7g): desk placement, priority kinds, visitor spacing and step-out.

Protected guarantees: INV-QUEUE-FIFO (no fact => the call order is admission order),
INV-QUEUE-ORDER-001 (placement and priority are append-only, revision-fenced,
idempotent facts; the staff read, the client's «ahead» and ``call_next`` follow the one
derived order), INV-QUEUE-ORDER-002 (the patient may set their own turn aside from
WhatsApp and get it back in the same place; never another person's turn, never a staff
kind), INV-QUEUE-NOTICE-002 (``queue_hold_return`` once per hold), INV-QUEUE-ORDER-003
(a called turn goes back to waiting only through a return fact: its place, next or last;
the call is retracted and the call notice is told again only for a new call).

Plausible defects that must turn this red: ``call_next`` ignoring placements or
priorities (two definitions of the order); a placement before a called anchor accepted;
a placement whose anchor left still moving the turn; the earlier of two placements
winning; a replayed placement appending a second fact; urgent not first, preferential
behind regular, the visitor called before ``n`` patients or interleaved with ``n = 0``;
the holder holding or releasing another person's turn, using ``until_event`` or a long
``until_time``; a released turn losing its place; the hold notice sent twice for one
hold, not sent again for a second hold, or «es el próximo» sent to a held turn.

Execution boundary: the real application over ASGI (runtime role) on PostgreSQL 18;
preconditions (tenant, parties, numbers) by the admin connection; outcomes read back
from authoritative rows and the public reads.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import pytest
from httpx import AsyncClient

from request_engine.entrypoints.worker.queue_turn_events import QueueTurnNoticeHandler
from request_engine.modules.communications.adapters.db.queue_turn_notice_intent import (
    PostgresQueueTurnNoticeIntent,
)
from request_engine.modules.queue.adapters.db.turn_notice_reader import PostgresTurnNoticeReader
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext

from .operational_support import PgConnection
from .tenant_sandbox import TenantSandbox, client_with_actors
from .test_queue_turns_http import (
    ANA,
    JUAN,
    call_next_turn,
    mine_tickets,
    remote_join,
    turn_headers,
    turn_party,
    turn_world,
)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
    pytest.mark.adversarial,
]

DESK = frozenset(
    {
        "queue.place",
        "queue.set_priority",
        "queue.operator_select",
        "queue.release_recall_hold",
        "queue.return_to_waiting",
    }
)
HOLDER = frozenset({"queue.recall_hold", "queue.release_recall_hold"})


def order_world(conn: PgConnection, prefix: str) -> tuple[TenantSandbox, dict[str, ActorContext]]:
    sandbox, actors = turn_world(conn, prefix)
    actors["staff"] = replace(actors["staff"], capabilities=actors["staff"].capabilities | DESK)
    actors["agent"] = replace(actors["agent"], capabilities=actors["agent"].capabilities | HOLDER)
    return sandbox, actors


async def check_in(
    client: AsyncClient, queue: UUID, party: UUID, priority: str | None = None
) -> dict[str, Any]:
    body: dict[str, object] = {"subject_party_id": str(party)}
    if priority is not None:
        body["priority"] = priority
    response = await client.post(
        f"/v1/queues/{queue}/check-in", json=body, headers=turn_headers(token="staff", key=True)
    )
    assert response.status_code == 201, response.text
    return cast(dict[str, Any], response.json())


async def staff_line(client: AsyncClient, queue: UUID) -> dict[str, dict[str, Any]]:
    response = await client.get(f"/v1/queues/{queue}/staff", headers=turn_headers(token="staff"))
    assert response.status_code == 200, response.text
    return {row["queue_entry_id"]: row for row in response.json()}


async def waiting_order(client: AsyncClient, queue: UUID, names: dict[str, str]) -> list[str]:
    rows = [row for row in (await staff_line(client, queue)).values() if row["status"] == "waiting"]
    assert all(row["order_position"] is not None for row in rows)
    rows.sort(key=lambda row: row["order_position"])
    assert [row["order_position"] for row in rows] == list(range(1, len(rows) + 1))
    return [names[row["queue_entry_id"]] for row in rows]


async def revision(client: AsyncClient, queue: UUID, entry_id: str) -> int:
    return int((await staff_line(client, queue))[entry_id]["queue_revision"])


async def place(
    client: AsyncClient,
    queue: UUID,
    entry_id: str,
    before: str | None,
    *,
    key: str | None = None,
    expected: int | None = None,
) -> Any:
    headers = turn_headers(token="staff", key=key is None)
    if key is not None:
        headers["Idempotency-Key"] = key
    return await client.post(
        f"/v1/queue-entries/{entry_id}/place",
        json={
            "before_queue_entry_id": before,
            "expected_revision": expected or await revision(client, queue, entry_id),
            "reason": "decisión de recepción",
        },
        headers=headers,
    )


async def set_priority(client: AsyncClient, queue: UUID, entry_id: str, kind: str) -> Any:
    return await client.post(
        f"/v1/queue-entries/{entry_id}/priority",
        json={"priority": kind, "expected_revision": await revision(client, queue, entry_id)},
        headers=turn_headers(token="staff", key=True),
    )


def _people(conn: PgConnection, org: UUID, *names: str) -> dict[str, UUID]:
    return {name: turn_party(conn, org, name, None) for name in names}


@pytest.mark.asyncio
async def test_without_facts_the_call_order_is_the_number_order(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = order_world(e2e_admin_conn, "order-none")
    queue = sandbox.queue_id
    people = _people(e2e_admin_conn, sandbox.organization_id, "a", "b", "c")
    async with client_with_actors(e2e_session_factory, actors) as client:
        entries = {name: await check_in(client, queue, party) for name, party in people.items()}
        names = {entry["id"]: name for name, entry in entries.items()}
        line = await staff_line(client, queue)
        assert all(row["priority"] == "none" for row in line.values())
        assert await waiting_order(client, queue, names) == ["a", "b", "c"]
        called = [await call_next_turn(client, queue) for _ in range(3)]
    assert [names[cast(dict[str, Any], item)["id"]] for item in called] == ["a", "b", "c"]
    assert e2e_admin_conn.execute(
        "SELECT (SELECT count(*) FROM request_engine.queue_entry_placements "
        "WHERE organization_id = %s), (SELECT count(*) FROM request_engine.queue_entry_priorities "
        "WHERE organization_id = %s)",
        (sandbox.organization_id, sandbox.organization_id),
    ).fetchone() == (0, 0)


@pytest.mark.asyncio
async def test_desk_placement_before_anchor_at_end_latest_wins_and_degrades_when_anchor_leaves(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = order_world(e2e_admin_conn, "order-place")
    org, queue = sandbox.organization_id, sandbox.queue_id
    people = _people(e2e_admin_conn, org, "a", "b", "c", "d", "e")
    async with client_with_actors(e2e_session_factory, actors) as client:
        e = {
            name: (await check_in(client, queue, party))["id"]
            for name, party in people.items()
            if name != "e"
        }
        names = {value: key for key, value in e.items()}

        # «Subir»: d just before b.
        before_revision = await revision(client, queue, e["d"])
        key = "place-d-before-b"
        moved = await place(client, queue, e["d"], e["b"], key=key)
        assert moved.status_code == 200, moved.text
        body = moved.json()
        assert body["action"] == "place" and body["position"] == 2
        assert body["revision"] == before_revision + 1
        assert await waiting_order(client, queue, names) == ["a", "d", "b", "c"]
        # Replay with the same key: same answer, one fact.
        replay = await place(client, queue, e["d"], e["b"], key=key, expected=before_revision)
        assert replay.status_code == 200 and replay.json() == body
        assert e2e_admin_conn.execute(
            "SELECT count(*) FROM request_engine.queue_entry_placements WHERE queue_entry_id = %s",
            (UUID(e["d"]),),
        ).fetchone() == (1,)

        # «Al final», then a later placement of the same turn wins.
        assert (await place(client, queue, e["a"], None)).status_code == 200
        assert await waiting_order(client, queue, names) == ["d", "b", "c", "a"]
        assert (await place(client, queue, e["a"], e["c"])).status_code == 200
        assert await waiting_order(client, queue, names) == ["d", "b", "a", "c"]

        # Stale revision, self anchor.
        stale = await place(client, queue, e["b"], e["d"], expected=99)
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "revision_conflict"
        own = await place(client, queue, e["b"], e["b"])
        assert own.status_code == 422, own.text
        assert own.json()["error"]["code"] == "queue_anchor_invalid"
        assert own.json()["error"]["details"]["reason"] == "self"

        # call_next follows the derived order: d first.
        first = await call_next_turn(client, queue)
        assert first is not None and first["id"] == e["d"]
        # A called anchor is refused; a called turn cannot be placed.
        gone = await place(client, queue, e["c"], e["d"])
        assert gone.status_code == 422 and gone.json()["error"]["details"]["reason"] == (
            "not_waiting"
        )
        called = await place(client, queue, e["d"], None, expected=first["revision"])
        assert called.status_code == 409, called.text
        assert called.json()["error"]["code"] == "queue_entry_not_waiting"

        # A newcomer e; b just before e; then e leaves (operator select): b's anchor is
        # gone, so b keeps the position the base order gives it - neither its placed spot
        # nor the end.
        e["e"] = (await check_in(client, queue, people["e"]))["id"]
        names[e["e"]] = "e"
        assert await waiting_order(client, queue, names) == ["b", "a", "c", "e"]
        assert (await place(client, queue, e["b"], e["e"])).status_code == 200
        assert await waiting_order(client, queue, names) == ["a", "c", "b", "e"]
        selected = await client.post(
            f"/v1/queue-entries/{e['e']}/operator-select",
            json={"reason": "urgent", "expected_revision": await revision(client, queue, e["e"])},
            headers=turn_headers(token="staff", key=True),
        )
        assert selected.status_code == 200, selected.text
        # a's placement (before c) still applies; b's placement degraded to nothing.
        assert await waiting_order(client, queue, names) == ["b", "a", "c"]

    events = e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.outbox_messages WHERE organization_id = %s "
        "AND event_type = 'queue.entry_placed.v1'",
        (org,),
    ).fetchone()
    audits = e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.audit_records WHERE organization_id = %s "
        "AND command_name = 'queue.place'",
        (org,),
    ).fetchone()
    assert events == (4,) and audits == (4,)
    # Facts are immutable even for the privileged connection's owner-less role path.
    with pytest.raises(Exception, match="immutable"):
        e2e_admin_conn.execute(
            "UPDATE request_engine.queue_entry_placements SET reason = 'x' "
            "WHERE organization_id = %s",
            (org,),
        )


@pytest.mark.asyncio
async def test_priority_tiers_and_visitor_spacing_drive_call_next(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = order_world(e2e_admin_conn, "order-priority")
    org, queue = sandbox.organization_id, sandbox.queue_id
    people = _people(e2e_admin_conn, org, "p1", "p2", "p3", "embarazada", "herida", "visitador")
    async with client_with_actors(e2e_session_factory, actors) as client:
        e: dict[str, str] = {}
        for name, party in people.items():
            kind = "visitor" if name == "visitador" else None
            e[name] = (await check_in(client, queue, party, kind))["id"]
        names = {value: key for key, value in e.items()}
        assert (
            await set_priority(client, queue, e["embarazada"], "preferential")
        ).status_code == 200
        urgent = await set_priority(client, queue, e["herida"], "urgent")
        assert urgent.status_code == 200, urgent.text
        assert urgent.json()["position"] == 1 and urgent.json()["priority"] == "urgent"
        line = await staff_line(client, queue)
        assert line[e["visitador"]]["priority"] == "visitor"
        # herida (urgent, counts as seen), embarazada, p1, then the visitor (3 patients),
        # then p2, p3.
        expected = ["herida", "embarazada", "p1", "visitador", "p2", "p3"]
        assert await waiting_order(client, queue, names) == expected
        calls = [await call_next_turn(client, queue) for _ in range(6)]
    assert [names[cast(dict[str, Any], item)["id"]] for item in calls] == expected


@pytest.mark.asyncio
async def test_visitors_after_every_patient_when_the_owner_sets_zero(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = order_world(e2e_admin_conn, "order-visitor-zero")
    org, queue = sandbox.organization_id, sandbox.queue_id
    people = _people(e2e_admin_conn, org, "visitador", "p1", "p2", "p3", "p4")
    async with client_with_actors(e2e_session_factory, actors) as client:
        current = (
            await client.get(f"/v1/queues/{queue}/policy", headers=turn_headers(token="staff"))
        ).json()
        assert current["visitor_every_n_patients"] == 3
        policy = {k: v for k, v in current.items() if k not in {"queue_id", "revision"}}
        stored = await client.put(
            f"/v1/queues/{queue}/policy",
            json={**policy, "visitor_every_n_patients": 0, "expected_revision": 0},
            headers=turn_headers(token="staff", key=True),
        )
        assert stored.status_code == 200 and stored.json()["visitor_every_n_patients"] == 0
        e: dict[str, str] = {}
        for name, party in people.items():
            kind = "visitor" if name == "visitador" else None
            e[name] = (await check_in(client, queue, party, kind))["id"]
        names = {value: key for key, value in e.items()}
        calls = [await call_next_turn(client, queue) for _ in range(5)]
    assert [names[cast(dict[str, Any], item)["id"]] for item in calls] == [
        "p1",
        "p2",
        "p3",
        "p4",
        "visitador",
    ]


@pytest.mark.asyncio
async def test_holder_steps_out_from_whatsapp_keeps_place_and_only_for_own_turn(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = order_world(e2e_admin_conn, "order-holder")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    ana = turn_party(e2e_admin_conn, org, "Ana", ANA)
    people = _people(e2e_admin_conn, org, "p1", "p3")
    async with client_with_actors(e2e_session_factory, actors) as client:
        p1 = await check_in(client, queue, people["p1"])
        juan_turn = await remote_join(client, queue, juan, JUAN)
        p3 = await check_in(client, queue, people["p3"])
        ana_turn = await remote_join(client, queue, ana, ANA)
        names = {p1["id"]: "p1", juan_turn["id"]: "juan", p3["id"]: "p3", ana_turn["id"]: "ana"}
        assert await waiting_order(client, queue, names) == ["p1", "juan", "p3", "ana"]
        ticket = (await mine_tickets(client, JUAN))[0]
        arrived = await client.post(
            f"/v1/queue-entries/{juan_turn['id']}/arrive",
            json={"expected_revision": ticket["expected_revision"]},
            headers=turn_headers(JUAN, key=True),
        )
        assert arrived.status_code == 200, arrived.text
        ticket = (await mine_tickets(client, JUAN))[0]
        assert ticket["present"] is True
        assert ticket["on_hold"] is False and ticket["recall_hold_id"] is None

        def hold_body(kind: str, **extra: object) -> dict[str, object]:
            return {
                "condition_kind": kind,
                "expected_revision": ticket["expected_revision"],
                **extra,
            }

        # Juan's number cannot set Ana's turn aside.
        foreign = await client.post(
            f"/v1/queue-entries/{ana_turn['id']}/recall-hold",
            json={"condition_kind": "until_customer_initiates", "expected_revision": 1},
            headers=turn_headers(JUAN, key=True),
        )
        assert foreign.status_code == 403, foreign.text
        # Holder kinds are restricted.
        staff_kind = await client.post(
            f"/v1/queue-entries/{juan_turn['id']}/recall-hold",
            json=hold_body("until_event", event_key="external_step_completed"),
            headers=turn_headers(JUAN, key=True),
        )
        assert staff_kind.status_code == 422, staff_kind.text
        assert staff_kind.json()["error"]["code"] == "holder_recall_hold_not_allowed"
        too_far = (datetime.now(UTC) + timedelta(hours=4)).isoformat()
        long_step = await client.post(
            f"/v1/queue-entries/{juan_turn['id']}/recall-hold",
            json=hold_body("until_time", until_at=too_far),
            headers=turn_headers(JUAN, key=True),
        )
        assert long_step.status_code == 422, long_step.text
        assert e2e_admin_conn.execute(
            "SELECT count(*) FROM request_engine.queue_entry_recall_holds "
            "WHERE organization_id = %s",
            (org,),
        ).fetchone() == (0,)

        held = await client.post(
            f"/v1/queue-entries/{juan_turn['id']}/recall-hold",
            json=hold_body("until_customer_initiates", reason="salió un momento"),
            headers=turn_headers(JUAN, key=True),
        )
        assert held.status_code == 200, held.text
        hold_id = held.json()["hold"]["id"]
        ticket = (await mine_tickets(client, JUAN))[0]
        assert ticket["on_hold"] is True and ticket["recall_hold_id"] == hold_id
        assert ticket["hold_kind"] == "until_customer_initiates"
        assert ticket["hold_until_at"] is None
        # Keeps its place in the line; p3 is no longer behind someone callable.
        assert await waiting_order(client, queue, names) == ["p1", "juan", "p3", "ana"]
        first = await call_next_turn(client, queue)
        second = await call_next_turn(client, queue)
        assert first is not None and first["id"] == p1["id"]
        assert second is not None and second["id"] == p3["id"]  # Juan is set aside

        # Ana's number cannot release Juan's hold.
        foreign_release = await client.post(
            f"/v1/queue-entries/{juan_turn['id']}/recall-hold/release",
            json={"hold_id": hold_id, "expected_revision": ticket["expected_revision"]},
            headers=turn_headers(ANA, key=True),
        )
        assert foreign_release.status_code == 403, foreign_release.text
        released = await client.post(
            f"/v1/queue-entries/{juan_turn['id']}/recall-hold/release",
            json={"hold_id": hold_id, "expected_revision": ticket["expected_revision"]},
            headers=turn_headers(JUAN, key=True),
        )
        assert released.status_code == 200, released.text
        ticket = (await mine_tickets(client, JUAN))[0]
        assert ticket["on_hold"] is False and ticket["ahead"]["total"] == 0
        # Back in the same place: before Ana (#4), who is at home anyway.
        assert await waiting_order(client, queue, names) == ["juan", "ana"]
        third = await call_next_turn(client, queue)
        assert third is not None and third["id"] == juan_turn["id"]
    audit = e2e_admin_conn.execute(
        "SELECT details->'subject_authority'->>'mode' FROM request_engine.audit_records "
        "WHERE organization_id = %s AND command_name = 'queue.recall_hold'",
        (org,),
    ).fetchall()
    assert audit == [("holder_contact",)]


@pytest.mark.asyncio
async def test_hold_return_notice_once_per_hold_and_no_next_notice_while_held(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = order_world(e2e_admin_conn, "order-hold-notice")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    people = _people(e2e_admin_conn, org, "p1", "p3", "p4")
    handler = QueueTurnNoticeHandler(
        PostgresTurnNoticeReader(e2e_session_factory),
        PostgresQueueTurnNoticeIntent(e2e_session_factory),
    )

    async def hold(client: AsyncClient) -> str:
        ticket = (await mine_tickets(client, JUAN))[0]
        response = await client.post(
            f"/v1/queue-entries/{juan_turn['id']}/recall-hold",
            json={
                "condition_kind": "until_customer_initiates",
                "expected_revision": ticket["expected_revision"],
            },
            headers=turn_headers(JUAN, key=True),
        )
        assert response.status_code == 200, response.text
        return cast(str, response.json()["hold"]["id"])

    def hold_notices() -> list[tuple[Any, ...]]:
        return e2e_admin_conn.execute(
            "SELECT purpose, dedupe_key, render_context->>'recall_hold_id' "
            "FROM request_engine.communication_tasks WHERE organization_id = %s "
            "AND source_id = %s ORDER BY created_at",
            (org, UUID(juan_turn["id"])),
        ).fetchall()

    async with client_with_actors(e2e_session_factory, actors) as client:
        await check_in(client, queue, people["p1"])
        juan_turn = await remote_join(client, queue, juan, JUAN)
        await check_in(client, queue, people["p3"])
        await check_in(client, queue, people["p4"])
        first_hold = await hold(client)
        assert await handler.notify_queue(org, queue) == 0  # the line has not moved yet
        await call_next_turn(client, queue)  # p1
        await handler.notify_queue(org, queue)
        await handler.notify_queue(org, queue)  # replay: nothing new
        notices = hold_notices()
        assert [row[0] for row in notices] == ["queue_hold_return"]
        assert notices[0][2] == first_hold and first_hold in notices[0][1]

        ticket = (await mine_tickets(client, JUAN))[0]
        released = await client.post(
            f"/v1/queue-entries/{juan_turn['id']}/recall-hold/release",
            json={"hold_id": first_hold, "expected_revision": ticket["expected_revision"]},
            headers=turn_headers(JUAN, key=True),
        )
        assert released.status_code == 200, released.text
        second_hold = await hold(client)
        await call_next_turn(client, queue)  # p3 (Juan set aside again)
        await handler.notify_queue(org, queue)
        await handler.notify_queue(org, queue)
    notices = hold_notices()
    assert [row[0] for row in notices] == ["queue_hold_return", "queue_hold_return"]
    assert [row[2] for row in notices] == [first_hold, second_hold]


async def return_turn(
    client: AsyncClient,
    entry_id: str,
    placement: str,
    expected: int,
    *,
    key: str | None = None,
) -> Any:
    headers = turn_headers(token="staff", key=key is None)
    if key is not None:
        headers["Idempotency-Key"] = key
    return await client.post(
        f"/v1/queue-entries/{entry_id}/return-to-waiting",
        json={"placement": placement, "expected_revision": expected, "reason": "no estaba"},
        headers=headers,
    )


def _called_notices(conn: PgConnection, entry_id: str) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT dedupe_key FROM request_engine.communication_tasks "
        "WHERE source_id = %s AND purpose = 'queue_called' ORDER BY created_at",
        (UUID(entry_id),),
    ).fetchall()


@pytest.mark.asyncio
async def test_called_patient_returns_to_waiting_keep_place_end_and_next(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = order_world(e2e_admin_conn, "order-return")
    org, queue = sandbox.organization_id, sandbox.queue_id
    people = {
        name: turn_party(e2e_admin_conn, org, name, number)
        for name, number in (("a", "+18095550301"), ("b", None), ("c", None), ("d", None))
    }
    handler = QueueTurnNoticeHandler(
        PostgresTurnNoticeReader(e2e_session_factory),
        PostgresQueueTurnNoticeIntent(e2e_session_factory),
    )
    async with client_with_actors(e2e_session_factory, actors) as client:
        e = {name: (await check_in(client, queue, party))["id"] for name, party in people.items()}
        names = {value: key for key, value in e.items()}

        first = await call_next_turn(client, queue)
        assert first is not None and first["id"] == e["a"]
        await handler.notify_queue(org, queue)
        assert len(_called_notices(e2e_admin_conn, e["a"])) == 1
        called_at = e2e_admin_conn.execute(
            "SELECT called_at FROM request_engine.queue_entries WHERE id = %s", (UUID(e["a"]),)
        ).fetchone()
        assert called_at is not None and called_at[0] is not None

        # keep_place: back at its own place (first by number); replay is idempotent.
        key = "return-a-keep"
        back = await return_turn(client, e["a"], "keep_place", first["revision"], key=key)
        assert back.status_code == 200, back.text
        body = back.json()
        assert (body["action"], body["placement"], body["position"]) == (
            "return_to_waiting",
            "keep_place",
            1,
        )
        assert body["revision"] == first["revision"] + 1
        replay = await return_turn(client, e["a"], "keep_place", first["revision"], key=key)
        assert replay.status_code == 200 and replay.json() == body
        row = e2e_admin_conn.execute(
            "SELECT status, called_at FROM request_engine.queue_entries WHERE id = %s",
            (UUID(e["a"]),),
        ).fetchone()
        assert row == ("waiting", None)
        facts = e2e_admin_conn.execute(
            "SELECT placement, called_at FROM request_engine.queue_entry_returns "
            "WHERE queue_entry_id = %s",
            (UUID(e["a"]),),
        ).fetchall()
        assert facts == [("keep_place", called_at[0])]
        line = await staff_line(client, queue)
        assert line[e["a"]]["status"] == "waiting" and line[e["a"]]["called_at"] is None
        assert await waiting_order(client, queue, names) == ["a", "b", "c", "d"]
        # Not «called» any more: no new «le están llamando».
        await handler.notify_queue(org, queue)
        assert len(_called_notices(e2e_admin_conn, e["a"])) == 1

        # Called again: told again, once for this call.
        again = await call_next_turn(client, queue)
        assert again is not None and again["id"] == e["a"]
        await handler.notify_queue(org, queue)
        await handler.notify_queue(org, queue)
        keys = [item[0] for item in _called_notices(e2e_admin_conn, e["a"])]
        assert len(keys) == 2 and "call-2" in keys[1]

        # end: last in line.
        last = await return_turn(client, e["a"], "end", again["revision"])
        assert last.status_code == 200 and last.json()["position"] == 4
        assert await waiting_order(client, queue, names) == ["b", "c", "d", "a"]

        # next: a turn called out of order goes back to the head, not to its own place.
        picked = await client.post(
            f"/v1/queue-entries/{e['d']}/operator-select",
            json={"reason": "urgent", "expected_revision": await revision(client, queue, e["d"])},
            headers=turn_headers(token="staff", key=True),
        )
        assert picked.status_code == 200, picked.text
        ahead = await return_turn(client, e["d"], "next", picked.json()["revision"])
        assert ahead.status_code == 200, ahead.text
        assert ahead.json()["position"] == 1
        assert ahead.json()["before_queue_entry_id"] == e["b"]
        assert await waiting_order(client, queue, names) == ["d", "b", "c", "a"]

        # Only a called turn; stale revision fenced.
        waiting = await return_turn(client, e["b"], "keep_place", 1)
        assert waiting.status_code == 409, waiting.text
        assert waiting.json()["error"]["code"] == "queue_entry_not_called"
        nxt = await call_next_turn(client, queue)
        assert nxt is not None and nxt["id"] == e["d"]
        stale = await return_turn(client, e["d"], "keep_place", nxt["revision"] - 1)
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "revision_conflict"

    # The database refuses called -> waiting without a return fact for that call.
    with pytest.raises(Exception, match="return fact"):
        e2e_admin_conn.execute(
            "UPDATE request_engine.queue_entries SET status = 'waiting', called_at = NULL, "
            "revision = revision + 1 WHERE id = %s",
            (UUID(e["d"]),),
        )
    events = e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.outbox_messages WHERE organization_id = %s "
        "AND event_type = 'queue.entry_returned.v1'",
        (org,),
    ).fetchone()
    audits = e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.audit_records WHERE organization_id = %s "
        "AND command_name = 'queue.return_to_waiting'",
        (org,),
    ).fetchone()
    assert events == (3,) and audits == (3,)


@pytest.mark.asyncio
async def test_a_returned_remote_turn_stays_remote_and_its_ticket_shows_waiting(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = order_world(e2e_admin_conn, "order-return-remote")
    org, queue = sandbox.organization_id, sandbox.queue_id
    juan = turn_party(e2e_admin_conn, org, "Juan", JUAN)
    async with client_with_actors(e2e_session_factory, actors) as client:
        turn = await remote_join(client, queue, juan, JUAN)
        picked = await client.post(
            f"/v1/queue-entries/{turn['id']}/operator-select",
            json={"reason": "operator_override", "expected_revision": turn["revision"]},
            headers=turn_headers(token="staff", key=True),
        )
        assert picked.status_code == 200, picked.text
        assert (await mine_tickets(client, JUAN))[0]["status"] == "called"
        back = await return_turn(client, turn["id"], "keep_place", picked.json()["revision"])
        assert back.status_code == 200, back.text
        ticket = (await mine_tickets(client, JUAN))[0]
        assert ticket["status"] == "waiting" and ticket["present"] is False
        assert ticket["now_serving_number"] is None  # the retracted call is not «van por»
        assert ticket["expected_revision"] == back.json()["revision"]
    assert e2e_admin_conn.execute(
        "SELECT arrived_at FROM request_engine.queue_entries WHERE id = %s", (UUID(turn["id"]),)
    ).fetchone() == (None,)
