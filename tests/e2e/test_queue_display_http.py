"""The waiting-room screen over HTTP (owner decision 2026-11-26, plan §13.4).

Protected guarantees: INV-QUEUE-DISPLAY-001 (screen settings are a revisioned,
idempotent owner command; a display code is unique among a business's active queues;
the doctor is a Resource of the same business) and INV-QUEUE-DISPLAY-002 (the display
read shows codes, the room, counts and - only when the business chose it - a short
name; never a full name, phone, document, priority kind, reason, Party or entry id; a
principal holding only ``queue.display_read`` reads the display and nothing else, and
never another business's queue). ``ticket_code`` is the same in the staff read, the
patient's ticket and the screen.

Plausible defects that must turn this red: the display read selecting names or phones
(or returning the staff projection); the short name leaking a surname or a second given
name; a remote turn still at home listed in «next»; «called» not most-recent-first; a
screen principal reading the staff list or changing settings; another business's queue
readable by id; settings applied over a stale revision, replayed twice, bumping the
revision when nothing changed, or accepting a letter another active queue shows or a
foreign doctor; ``ticket_code`` differing between surfaces.

Execution boundary: the real application over ASGI with the runtime role on PostgreSQL
18. Preconditions (tenant, parties with phones, a second queue, a second business, the
supply authority Representation) use the admin connection; turns are created and called
through the API; outcomes are read back over HTTP and from authoritative rows.
"""

from datetime import datetime, time
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient

from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext, PrincipalKind

from .operational_support import PgConnection
from .tenant_sandbox import TenantSandbox, client_with_actors, seed_tenant_sandbox
from .test_queue_turns_http import (
    STAFF,
    call_next_turn,
    desk_check_in,
    mine_tickets,
    remote_join,
    turn_party,
    turn_world,
)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
    pytest.mark.adversarial,
    pytest.mark.security,
]

ROSA, LUIS, ANA, JUAN = "+18095550411", "+18095550422", "+18095550433", "+18095550444"
DESK = STAFF | {"queue.configure", "queue.list"}
DISPLAY_KEYS = {
    "queue_id",
    "display_name",
    "display_code",
    "room_label",
    "resource_display_name",
    "location_name",
    "timezone",
    "service_date",
    "open",
    "starts_at",
    "delay",
    "called",
    "next",
    "waiting_count",
    "in_service_count",
    "served_count",
    "generated_at",
}


def _supply_authority(conn: PgConnection, sandbox: TenantSandbox) -> None:
    conn.execute(
        "INSERT INTO request_engine.representations (organization_id, principal_id, "
        "represented_party_id, authority_kind, scope_key, valid_until) VALUES "
        "(%s, %s, %s, 'delegated', 'operations.manage_supply', "
        "clock_timestamp() + interval '1 day')",
        (sandbox.organization_id, sandbox.principal_id, sandbox.party_id),
    )


def _revision(conn: PgConnection, queue: UUID) -> int:
    row = conn.execute(
        "SELECT revision FROM request_engine.service_queues WHERE id = %s", (queue,)
    ).fetchone()
    assert row is not None
    return cast(int, row[0])


def _settings(sandbox: TenantSandbox, revision: int, **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "authority_party_id": str(sandbox.party_id),
        "expected_revision": revision,
        "resource_id": str(sandbox.resource_id),
        "display_code": "B",
        "room_label": "Consultorio 3",
        "ticket_numbering": "per_day",
        "display_names": "none",
    }
    body.update(overrides)
    return body


async def _put(
    client: AsyncClient, queue: UUID, body: dict[str, object], key: str | None = None
) -> Any:
    return await client.put(
        f"/v1/queues/{queue}/display-settings",
        json=body,
        headers={"Authorization": "Bearer staff", "Idempotency-Key": key or uuid4().hex},
    )


async def _display(client: AsyncClient, queue: UUID, token: str = "screen") -> Any:
    return await client.get(
        f"/v1/queues/{queue}/display", headers={"Authorization": f"Bearer {token}"}
    )


@pytest.mark.asyncio
async def test_screen_shows_codes_room_and_counts_and_never_personal_data(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox, actors = turn_world(e2e_admin_conn, "queue-display")
    other = seed_tenant_sandbox(e2e_admin_conn, "queue-display-other")
    org, queue = sandbox.organization_id, sandbox.queue_id
    _supply_authority(e2e_admin_conn, sandbox)
    actors["staff"] = ActorContext(org, sandbox.principal_id, frozenset(DESK))
    actors["screen"] = ActorContext(
        org,
        sandbox.principal_id,
        frozenset({"queue.display_read"}),
        principal_kind=PrincipalKind.INTEGRATION,
    )
    rosa = turn_party(e2e_admin_conn, org, "Rosa María Pérez Gómez", ROSA)
    luis = turn_party(e2e_admin_conn, org, "Luis Almonte", LUIS)
    ana = turn_party(e2e_admin_conn, org, "Ana Rodríguez Peña", ANA)
    juan = turn_party(e2e_admin_conn, org, "Juan Tavárez", JUAN)
    second_queue = cast(
        UUID,
        e2e_admin_conn.execute(
            "INSERT INTO request_engine.service_queues (organization_id, location_id, "
            "queue_key, display_name) VALUES (%s, %s, %s, 'Laboratorio') RETURNING id",
            (org, sandbox.location_id, f"lab-{uuid4().hex}"),
        ).fetchone()[0],  # type: ignore[index]
    )
    resource_name = cast(
        str,
        e2e_admin_conn.execute(
            "SELECT display_name FROM request_engine.resources WHERE id = %s",
            (sandbox.resource_id,),
        ).fetchone()[0],  # type: ignore[index]
    )

    async with client_with_actors(e2e_session_factory, actors) as client:
        # --- settings: revisioned, idempotent, no-op without change, validated ---
        start = _revision(e2e_admin_conn, queue)
        stale = await _put(client, queue, _settings(sandbox, start + 5))
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "service_queue_revision_conflict"
        key = uuid4().hex
        body = _settings(sandbox, start)
        applied = await _put(client, queue, body, key)
        assert applied.status_code == 200, applied.text
        assert applied.json() == {
            "queue_id": str(queue),
            "resource_id": str(sandbox.resource_id),
            "display_code": "B",
            "room_label": "Consultorio 3",
            "ticket_numbering": "per_day",
            "display_names": "none",
            "active": True,
            "revision": start + 1,
        }
        replay = await _put(client, queue, body, key)
        assert replay.json() == applied.json()
        same = await _put(client, queue, _settings(sandbox, start + 1))
        assert same.status_code == 200 and same.json()["revision"] == start + 1
        assert _revision(e2e_admin_conn, queue) == start + 1
        changes = e2e_admin_conn.execute(
            "SELECT count(*) FROM request_engine.outbox_messages "
            "WHERE aggregate_id = %s AND event_type = 'service_queue.display_settings_changed.v1'",
            (queue,),
        ).fetchone()
        assert changes == (1,)
        taken = await _put(
            client,
            second_queue,
            _settings(sandbox, _revision(e2e_admin_conn, second_queue), resource_id=None),
        )
        assert taken.status_code == 409
        assert taken.json()["error"]["code"] == "queue_display_code_taken"
        foreign_doctor = await _put(
            client,
            second_queue,
            _settings(
                sandbox,
                _revision(e2e_admin_conn, second_queue),
                display_code="L",
                resource_id=str(other.resource_id),
            ),
        )
        assert foreign_doctor.status_code == 422
        assert foreign_doctor.json()["error"]["code"] == "tenant_reference_not_usable"
        bad_code = await _put(client, second_queue, _settings(sandbox, 1, display_code="b7"))
        assert bad_code.status_code == 422
        listed = await client.get("/v1/queues", headers={"Authorization": "Bearer staff"})
        assert listed.status_code == 200, listed.text
        mine = next(item for item in listed.json() if item["id"] == str(queue))
        assert (mine["display_code"], mine["room_label"], mine["ticket_numbering"]) == (
            "B",
            "Consultorio 3",
            "per_day",
        )
        assert mine["resource_id"] == str(sandbox.resource_id)

        # --- turns: three in the room, one at home ---
        for party in (rosa, luis, ana):
            await desk_check_in(client, queue, party)
        remote = await remote_join(client, queue, juan, JUAN)
        assert remote["ticket_number"] == 4
        first = await call_next_turn(client, queue)
        second = await call_next_turn(client, queue)
        assert first is not None and second is not None

        # --- the screen ---
        shown = await _display(client, queue)
        assert shown.status_code == 200, shown.text
        assert shown.headers["cache-control"] == "no-store"
        view = shown.json()
        assert set(view) == DISPLAY_KEYS
        assert view["queue_id"] == str(queue)
        assert (view["display_code"], view["room_label"]) == ("B", "Consultorio 3")
        assert view["resource_display_name"] == resource_name
        assert view["open"] is True
        assert [(t["ticket_code"], t["room_label"], t["short_name"]) for t in view["called"]] == [
            ("B2", "Consultorio 3", None),
            ("B1", "Consultorio 3", None),
        ]
        assert view["next"] == [{"ticket_code": "B3", "short_name": None}]
        assert (view["waiting_count"], view["in_service_count"], view["served_count"]) == (1, 0, 0)
        text = shown.text
        for secret in (
            "Rosa",
            "Pérez",
            "Almonte",
            "Rodríguez",
            "Tavárez",
            "809555",
            str(rosa),
            str(juan),
            str(first["id"]),
            str(remote["id"]),
            "urgent",
            "priority",
        ):
            assert secret not in text, secret

        # --- short names only when the business chose them ---
        short = await _put(
            client,
            queue,
            _settings(sandbox, _revision(e2e_admin_conn, queue), display_names="short"),
        )
        assert short.status_code == 200, short.text
        named = (await _display(client, queue)).json()
        assert [t["short_name"] for t in named["called"]] == ["Luis A.", "Rosa P."]
        assert named["next"] == [{"ticket_code": "B3", "short_name": "Ana R."}]
        named_text = (await _display(client, queue)).text
        for secret in ("María", "Pérez", "Gómez", "Almonte", "Rodríguez", "Peña", "809555"):
            assert secret not in named_text, secret

        # --- the screen principal can do nothing else ---
        staff_list = await client.get(
            f"/v1/queues/{queue}/staff", headers={"Authorization": "Bearer screen"}
        )
        assert staff_list.status_code == 403
        assert staff_list.json()["error"]["code"] == "capability_required"
        change = await client.put(
            f"/v1/queues/{queue}/display-settings",
            json=_settings(sandbox, _revision(e2e_admin_conn, queue)),
            headers={"Authorization": "Bearer screen", "Idempotency-Key": uuid4().hex},
        )
        assert change.status_code == 403
        foreign = await _display(client, other.queue_id)
        assert foreign.status_code == 404
        assert foreign.json()["error"]["code"] == "queue_not_found"
        no_grant = await _display(client, queue, token="agent")
        assert no_grant.status_code == 403

        # --- the same code everywhere ---
        staff = await client.get(
            f"/v1/queues/{queue}/staff", headers={"Authorization": "Bearer staff"}
        )
        assert staff.status_code == 200, staff.text
        assert sorted(item["ticket_code"] for item in staff.json()) == ["B1", "B2", "B3", "B4"]
        tickets = await mine_tickets(client, JUAN)
        assert [(t["ticket_number"], t["ticket_code"]) for t in tickets] == [(4, "B4")]
        assert tickets[0]["now_serving_code"] == "B2"

        # --- a queue without a letter shows the bare number ---
        bare = await _put(
            client,
            queue,
            _settings(sandbox, _revision(e2e_admin_conn, queue), display_code=None),
        )
        assert bare.status_code == 200, bare.text
        assert [t["ticket_code"] for t in (await _display(client, queue)).json()["called"]] == [
            "2",
            "1",
        ]


@pytest.mark.asyncio
async def test_screen_tells_the_day_start_a_reported_delay_and_a_closed_day(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    # Catches: the screen ignoring the session's start or the desk's reported delay, or
    # showing a queue «open» on a weekday none of its sessions runs.
    sandbox, actors = turn_world(e2e_admin_conn, "queue-display-day")
    org, queue = sandbox.organization_id, sandbox.queue_id
    actors["staff"] = ActorContext(
        org,
        sandbox.principal_id,
        frozenset(DESK | {"queue.configure_sessions", "queue.report_delay"}),
    )
    actors["screen"] = ActorContext(
        org, sandbox.principal_id, frozenset({"queue.display_read"}), PrincipalKind.INTEGRATION
    )
    row = e2e_admin_conn.execute(
        "SELECT (clock_timestamp() AT TIME ZONE request_engine.service_queue_timezone(%s, %s))"
        "::date, request_engine.service_queue_timezone(%s, %s)",
        (org, queue, org, queue),
    ).fetchone()
    assert row is not None
    today, zone = row[0], ZoneInfo(cast(str, row[1]))
    closed_queue = cast(
        UUID,
        e2e_admin_conn.execute(
            "INSERT INTO request_engine.service_queues (organization_id, location_id, "
            "queue_key, display_name) VALUES (%s, %s, %s, 'Tarde') RETURNING id",
            (org, sandbox.location_id, f"tarde-{uuid4().hex}"),
        ).fetchone()[0],  # type: ignore[index]
    )
    other_day = today.isoweekday() % 7 + 1
    e2e_admin_conn.execute(
        "INSERT INTO request_engine.queue_sessions (organization_id, service_queue_id, "
        "display_name, iso_weekdays, starts_at, created_by_principal_id, "
        "updated_by_principal_id) VALUES (%s, %s, 'Tarde', ARRAY[%s]::smallint[], '14:00', "
        "%s, %s)",
        (org, closed_queue, other_day, sandbox.principal_id, sandbox.principal_id),
    )
    staff = {"Authorization": "Bearer staff"}
    async with client_with_actors(e2e_session_factory, actors) as client:
        created = await client.post(
            f"/v1/queues/{queue}/sessions",
            json={
                "display_name": "Todo el día",
                "iso_weekdays": [1, 2, 3, 4, 5, 6, 7],
                "starts_at": "00:00",
            },
            headers={**staff, "Idempotency-Key": uuid4().hex},
        )
        assert created.status_code == 201, created.text
        delayed = await client.post(
            f"/v1/queues/{queue}/delays",
            json={
                "service_date": today.isoformat(),
                "starts_at_local": "23:30",
                "reason": "congreso",
            },
            headers={**staff, "Idempotency-Key": uuid4().hex},
        )
        assert delayed.status_code == 201, delayed.text
        view = (await _display(client, queue)).json()
        assert view["open"] is True
        assert datetime.fromisoformat(view["starts_at"]) == datetime.combine(
            today, time(0, 0), zone
        )
        assert datetime.fromisoformat(view["delay"]["starts_at"]) == datetime.combine(
            today, time(23, 30), zone
        )
        assert "congreso" not in (await _display(client, queue)).text
        closed = (await _display(client, closed_queue)).json()
        assert (closed["open"], closed["starts_at"], closed["delay"]) == (False, None, None)
