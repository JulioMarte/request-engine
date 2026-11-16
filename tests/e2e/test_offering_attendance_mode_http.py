"""Service attendance mode (F1, ADR 0030): a service attended by arrival offers no times.

Protected guarantee: INV-OFFERING-ATTENDANCE-MODE-001 — when the effective booking
policy of an offering says ``attendance_mode = arrival``, ``appointments_find_slots``
and every timed booking answer ``409 offering_is_arrival_only`` naming the active
service queues linked to the offering, and no Reservation is created; ``both`` and the
default ``appointment`` behave exactly as before; the public catalog read tells the mode.

Plausible defects that must turn this red: the mode stored but not read by the slot
search (times still offered); the slot search refusing but the booking path (an option
obtained before the change) still creating a Reservation; the error without the queue to
use; ``appointment`` written into the stored JSON (changing pre-F1 policies'
fingerprints); ``both`` treated as arrival; the catalog read ignoring the override and
reporting the bootstrap policy.

Execution boundary: the real application over ASGI with the runtime role on
PostgreSQL 18; the policy is changed through ``catalog_manage_offering_version_booking_policy``
(current ``catalog.manage`` grant and exact ``operations.manage_terms`` Representation,
seeded as preconditions). Oracles: authoritative ``offering_version_booking_policies`` and
``reservations`` rows read with the admin connection.
"""

from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient

from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext

from .operational_support import PgConnection
from .tenant_sandbox import (
    ALL_PUBLIC_CAPABILITIES,
    TenantSandbox,
    auth,
    client_with_actors,
    first_slot,
    seed_tenant_sandbox,
)

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.contract, pytest.mark.invariant]


def _grant_policy_authority(conn: PgConnection, sandbox: TenantSandbox) -> None:
    conn.execute(
        "INSERT INTO request_engine.representations (organization_id, principal_id, "
        "represented_party_id, authority_kind, scope_key, valid_until) VALUES "
        "(%s, %s, %s, 'self', 'operations.manage_terms', clock_timestamp() + interval '1 day')",
        (sandbox.organization_id, sandbox.principal_id, sandbox.party_id),
    )
    conn.execute(
        "INSERT INTO request_engine.principal_authority_grants "
        "(organization_id,principal_id,principal_plane,authority_plane,capability_key, "
        "granted_by_principal_id,provenance_kind,provenance_reference) "
        "VALUES (%s,%s,'tenant','operational','catalog.manage',%s, "
        "'operator','proof:attendance-mode')",
        (sandbox.organization_id, sandbox.principal_id, sandbox.principal_id),
    )


async def _set_mode(
    client: AsyncClient, sandbox: TenantSandbox, revision: int, mode: str | None
) -> dict[str, Any]:
    policy: dict[str, object] = {"slot_step_minutes": 30}
    if mode is not None:
        policy["attendance_mode"] = mode
    response = await client.put(
        f"/v1/catalog/offerings/{sandbox.offering_version_id}/booking-policy",
        json={
            "authority_party_id": str(sandbox.party_id),
            "expected_revision": revision,
            "booking_policy": policy,
        },
        headers=auth(sandbox, idempotency_key=uuid4().hex),
    )
    assert response.status_code == 200, response.text
    return cast(dict[str, Any], response.json())


def _stored_policy(conn: PgConnection, sandbox: TenantSandbox, revision: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT booking_policy FROM request_engine.offering_version_booking_policies "
        "WHERE offering_version_id = %s AND revision = %s",
        (sandbox.offering_version_id, revision),
    ).fetchone()
    assert row is not None
    return cast(dict[str, Any], row[0])


async def _catalog_mode(client: AsyncClient, sandbox: TenantSandbox) -> str:
    response = await client.get(
        f"/v1/catalog/offerings/{sandbox.offering_key}", headers=auth(sandbox)
    )
    assert response.status_code == 200, response.text
    return cast(str, response.json()["attendance_mode"])


def _reservations(conn: PgConnection, sandbox: TenantSandbox) -> int:
    row = conn.execute(
        "SELECT count(*) FROM request_engine.reservations WHERE organization_id = %s",
        (sandbox.organization_id,),
    ).fetchone()
    assert row is not None
    return int(row[0])


@pytest.mark.asyncio
async def test_arrival_only_service_offers_and_books_no_times_and_names_its_queue(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox = seed_tenant_sandbox(e2e_admin_conn, "attendance-mode")
    _grant_policy_authority(e2e_admin_conn, sandbox)
    # A second, closed queue of the same service is not offered as the place to go.
    e2e_admin_conn.execute(
        "INSERT INTO request_engine.service_queues (organization_id, location_id, offering_id, "
        "queue_key, display_name, active) VALUES (%s, %s, %s, %s, 'Cerrada', false)",
        (sandbox.organization_id, sandbox.location_id, sandbox.offering_id, f"q-{uuid4().hex}"),
    )
    actor = ActorContext(
        organization_id=sandbox.organization_id,
        principal_id=sandbox.principal_id,
        capabilities=ALL_PUBLIC_CAPABILITIES | {"catalog.manage"},
    )
    async with client_with_actors(e2e_session_factory, {sandbox.token: actor}) as client:
        # Default (bootstrap policy without the key): appointment.
        assert await _catalog_mode(client, sandbox) == "appointment"
        option = await first_slot(client, sandbox)

        explicit = await _set_mode(client, sandbox, 0, "appointment")
        assert explicit["policy"]["attendance_mode"] == "appointment"
        # Stored JSON keeps the pre-F1 shape for the default.
        assert "attendance_mode" not in _stored_policy(e2e_admin_conn, sandbox, 1)

        arrival = await _set_mode(client, sandbox, 1, "arrival")
        assert arrival["policy"]["attendance_mode"] == "arrival"
        assert _stored_policy(e2e_admin_conn, sandbox, 2)["attendance_mode"] == "arrival"
        assert await _catalog_mode(client, sandbox) == "arrival"

        slots = await client.get(
            "/v1/appointments/slots",
            params={
                "offering_version_id": str(sandbox.offering_version_id),
                "location_id": str(sandbox.location_id),
                "window_start": "2030-01-07T13:00:00+00:00",
                "window_end": "2030-01-07T16:00:00+00:00",
            },
            headers=auth(sandbox),
        )
        assert slots.status_code == 409, slots.text
        error = slots.json()["error"]
        assert error["code"] == "offering_is_arrival_only"
        assert error["details"] == {
            "offering_id": str(sandbox.offering_id),
            "offering_version_id": str(sandbox.offering_version_id),
            "queues": [
                {
                    "queue_id": str(sandbox.queue_id),
                    "display_name": error["details"]["queues"][0]["display_name"],
                }
            ],
        }

        # An option obtained while times were offered cannot be booked any more.
        before = _reservations(e2e_admin_conn, sandbox)
        booked = await client.post(
            "/v1/appointments",
            json={"option_id": option["option_id"], "subject_party_id": str(sandbox.party_id)},
            headers=auth(sandbox, idempotency_key=uuid4().hex),
        )
        assert booked.status_code == 409, booked.text
        assert booked.json()["error"]["code"] == "offering_is_arrival_only"
        assert _reservations(e2e_admin_conn, sandbox) == before

        # Both: times are offered and booked again.
        both = await _set_mode(client, sandbox, 2, "both")
        assert both["policy"]["attendance_mode"] == "both"
        assert await _catalog_mode(client, sandbox) == "both"
        fresh = await first_slot(client, sandbox)
        booked = await client.post(
            "/v1/appointments",
            json={"option_id": fresh["option_id"], "subject_party_id": str(sandbox.party_id)},
            headers=auth(sandbox, idempotency_key=uuid4().hex),
        )
        assert booked.status_code == 201, booked.text
        assert _reservations(e2e_admin_conn, sandbox) == before + 1


@pytest.mark.asyncio
async def test_unknown_attendance_mode_is_rejected_and_stores_nothing(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox = seed_tenant_sandbox(e2e_admin_conn, "attendance-mode-bad")
    _grant_policy_authority(e2e_admin_conn, sandbox)
    actor = ActorContext(
        organization_id=sandbox.organization_id,
        principal_id=sandbox.principal_id,
        capabilities=ALL_PUBLIC_CAPABILITIES | {"catalog.manage"},
    )
    async with client_with_actors(e2e_session_factory, {sandbox.token: actor}) as client:
        response = await client.put(
            f"/v1/catalog/offerings/{sandbox.offering_version_id}/booking-policy",
            json={
                "authority_party_id": str(sandbox.party_id),
                "expected_revision": 0,
                "booking_policy": {"attendance_mode": "walk_in"},
            },
            headers=auth(sandbox, idempotency_key=uuid4().hex),
        )
        assert response.status_code == 422, response.text
    row = e2e_admin_conn.execute(
        "SELECT count(*) FROM request_engine.offering_version_booking_policies "
        "WHERE offering_version_id = %s",
        (UUID(str(sandbox.offering_version_id)),),
    ).fetchone()
    assert row is not None and row[0] == 0
