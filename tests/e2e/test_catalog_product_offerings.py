"""Non-appointment products (priced per unit, quoted through Requests) in the catalog.

Protected guarantee: INV-CATALOG-PRODUCT-OFFERING-001.

Plausible defects that must turn this red:

* ``duration_minutes`` still required for every offering (a hardware-store product
  such as a gallon of paint could not be created at all);
* a bookable offering accepted without a duration, or a non-bookable offering that
  is neither bookable nor requestable accepted without one (a useless product);
* ``unit_label`` dropped, untrimmed, or lost when a new OfferingVersion supersedes
  the first one;
* ``unit_label`` folded into every fingerprint, changing replay semantics for
  existing callers, or a label change replayed as the original result;
* Booking treating a duration-less product as bookable.

Execution boundary: the real public and operational applications over ASGI with
the least-privilege runtime role on PostgreSQL 18. The tenant, its principal and
its operator grants are provisioning preconditions inserted with the admin
connection; every catalog fact is created through HTTP and checked against the
owner tables through the admin connection, not only from the HTTP response.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from request_engine.entrypoints.http.app import create_app
from request_engine.entrypoints.http.operational_app import create_operational_app
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext

from . import operational_support as support
from .tenant_sandbox import SandboxResolver

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.contract, pytest.mark.invariant]

_SIGNING_KEY = b"request-engine-catalog-product-offerings-key"

_CAPABILITIES = frozenset(
    {
        "organization.bootstrap",
        "parties.register",
        "catalog.manage",
        "catalog.search_offerings",
        "catalog.get_offering_details",
        "appointments.find_slots",
    }
)


@dataclass(frozen=True, slots=True)
class _Tenant:
    organization_id: UUID
    principal_id: UUID
    token: str


def _auth(tenant: _Tenant, *, idempotency_key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {tenant.token}"}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def _key(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


def _seed_tenant(conn: support.PgConnection) -> _Tenant:
    suffix = uuid4().hex
    row = conn.execute(
        """
        WITH organization AS (
            INSERT INTO request_engine.organizations (organization_key, display_name)
            VALUES (%s, %s)
            RETURNING id
        ), principal AS (
            INSERT INTO request_engine.principals (
                organization_id, principal_kind, external_subject
            ) SELECT id, 'agent', %s FROM organization RETURNING organization_id, id
        )
        SELECT organization.id, principal.id FROM organization, principal
        """,
        (f"ferreteria-{suffix}", f"Ferretería {suffix[:10]}", f"bootstrap-{suffix}"),
    ).fetchone()
    assert row is not None
    conn.execute(
        "INSERT INTO request_engine.principal_authority_grants "
        "(organization_id,principal_id,principal_plane,authority_plane,capability_key, "
        "granted_by_principal_id,provenance_kind,provenance_reference) "
        "VALUES (%s,%s,'tenant','operational','catalog.manage',%s, "
        "'operator','proof:catalog-product-offerings')",
        (row[0], row[1], row[1]),
    )
    return _Tenant(cast(UUID, row[0]), cast(UUID, row[1]), f"token-{suffix}")


def _clients(factory: SessionFactory, tenant: _Tenant) -> tuple[AsyncClient, AsyncClient]:
    actor = ActorContext(
        organization_id=tenant.organization_id,
        principal_id=tenant.principal_id,
        capabilities=_CAPABILITIES,
    )
    resolver = SandboxResolver({tenant.token: actor})
    public = create_app(
        session_factory=factory,
        actor_resolver=resolver,
        appointment_option_signing_key=_SIGNING_KEY,
    )
    operations = create_operational_app(session_factory=factory, actor_resolver=resolver)
    return (
        AsyncClient(transport=ASGITransport(app=public), base_url="http://test"),
        AsyncClient(transport=ASGITransport(app=operations), base_url="http://test"),
    )


async def _authority(client: AsyncClient, tenant: _Tenant) -> UUID:
    party = await client.post(
        "/v1/parties",
        json={"party_kind": "organization", "display_name": "Ferretería Ochoa"},
        headers=_auth(tenant, idempotency_key=_key("party")),
    )
    assert party.status_code == 201, party.text
    party_id = UUID(cast(str, party.json()["party_id"]))
    bootstrap = await client.post(
        "/v1/organization/bootstrap-operational-authority",
        json={"authority_party_id": str(party_id)},
        headers=_auth(tenant, idempotency_key=_key("bootstrap")),
    )
    assert bootstrap.status_code == 200, bootstrap.text
    return party_id


async def _post_offering(
    client: AsyncClient, tenant: _Tenant, body: dict[str, object], *, key: str | None = None
) -> Any:
    return await client.post(
        "/v1/catalog/offerings",
        json=body,
        headers=_auth(tenant, idempotency_key=key or _key("offering")),
    )


def _version_row(conn: support.PgConnection, version_id: UUID) -> tuple[Any, ...]:
    row = conn.execute(
        "SELECT duration_minutes, bookable, requestable, public_data "
        "FROM request_engine.offering_versions WHERE id = %s",
        (version_id,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def _count(conn: support.PgConnection, tenant: _Tenant) -> int:
    row = conn.execute(
        "SELECT count(*) FROM request_engine.offerings WHERE organization_id = %s",
        (tenant.organization_id,),
    ).fetchone()
    assert row is not None
    return cast(int, row[0])


@pytest.mark.asyncio
async def test_per_unit_product_is_created_priced_read_back_and_never_bookable(
    e2e_admin_conn: support.PgConnection,
    e2e_session_factory: SessionFactory,
) -> None:
    tenant = _seed_tenant(e2e_admin_conn)
    client, operations = _clients(e2e_session_factory, tenant)
    async with client, operations:
        party_id = await _authority(client, tenant)
        offering_key = f"pintura-blanca-{uuid4().hex[:10]}"
        body: dict[str, object] = {
            "authority_party_id": str(party_id),
            "offering_key": offering_key,
            "display_name": "Pintura blanca satinada",
            "bookable": False,
            "requestable": True,
            "unit_label": "  galón  ",
        }
        key = _key("product")
        created = await _post_offering(client, tenant, body, key=key)
        assert created.status_code == 201, created.text
        version_id = UUID(cast(str, created.json()["offering_version_id"]))
        offering_id = UUID(cast(str, created.json()["offering_id"]))
        assert created.json()["requirement_ids"] == []
        assert _version_row(e2e_admin_conn, version_id) == (
            None,
            False,
            True,
            {"unit_label": "galón"},
        )

        # Idempotent replay returns the original result and writes nothing new.
        replay = await _post_offering(client, tenant, body, key=key)
        assert replay.status_code == 201, replay.text
        assert replay.json() == created.json()
        # The same key with a different label is a different command, not a replay.
        changed = await _post_offering(client, tenant, {**body, "unit_label": "litro"}, key=key)
        assert changed.status_code == 409, changed.text
        assert _count(e2e_admin_conn, tenant) == 1

        terms = await operations.put(
            f"/v1/operations/offering-versions/{version_id}/booking-terms",
            json={"authority_party_id": str(party_id), "amount": "1250.00", "currency": "DOP"},
            headers=_auth(tenant, idempotency_key=_key("terms")),
        )
        assert terms.status_code == 200, terms.text
        stored_terms = e2e_admin_conn.execute(
            "SELECT amount, currency FROM request_engine.offering_version_booking_terms "
            "WHERE offering_version_id = %s",
            (version_id,),
        ).fetchall()
        assert [tuple(row) for row in stored_terms] == [(Decimal("1250.00"), "DOP")]

        search = await client.get(
            "/v1/catalog/offerings",
            params={"search_text": "Pintura", "requestable": "true"},
            headers=_auth(tenant),
        )
        assert search.status_code == 200, search.text
        items = search.json()["items"]
        assert [item["offering_key"] for item in items] == [offering_key]
        latest = items[0]["latest_version"]
        assert latest["id"] == str(version_id)
        assert latest["duration_minutes"] is None
        assert latest["bookable"] is False
        assert latest["requestable"] is True
        assert latest["public_data"] == {"unit_label": "galón"}
        assert latest["currency"] == "DOP"
        assert float(latest["amount"]) == 1250.0
        bookable_only = await client.get(
            "/v1/catalog/offerings", params={"bookable": "true"}, headers=_auth(tenant)
        )
        assert bookable_only.status_code == 200, bookable_only.text
        assert bookable_only.json()["items"] == []

        details = await client.get(f"/v1/catalog/offerings/{offering_key}", headers=_auth(tenant))
        assert details.status_code == 200, details.text
        detail_version = details.json()["latest_version"]
        # The details route excludes null fields, so a missing duration reads as absent.
        assert detail_version.get("duration_minutes") is None
        assert detail_version["bookable"] is False
        assert detail_version["requestable"] is True
        assert detail_version["public_data"] == {"unit_label": "galón"}
        assert (detail_version["currency"], float(detail_version["amount"])) == ("DOP", 1250.0)

        slots = await client.get(
            "/v1/appointments/slots",
            params={
                "offering_version_id": str(version_id),
                "location_id": str(uuid4()),
                "window_start": datetime(2030, 1, 7, 13, tzinfo=UTC).isoformat(),
                "window_end": datetime(2030, 1, 7, 16, tzinfo=UTC).isoformat(),
            },
            headers=_auth(tenant),
        )
        assert slots.status_code == 409, slots.text
        assert slots.json()["error"]["code"] == "offering_not_bookable"

        # A price change appends version 2 without a duration and keeps the unit label.
        superseded = await operations.post(
            f"/v1/operations/offerings/{offering_id}/versions",
            json={
                "authority_party_id": str(party_id),
                "expected_current_offering_version_id": str(version_id),
                "booking_terms": {"amount": "1300.00", "currency": "DOP"},
            },
            headers=_auth(tenant, idempotency_key=_key("supersede")),
        )
        assert superseded.status_code == 201, superseded.text
        assert superseded.json()["duration_minutes"] is None
        new_version_id = UUID(cast(str, superseded.json()["offering_version_id"]))
        assert _version_row(e2e_admin_conn, new_version_id) == (
            None,
            False,
            True,
            {"unit_label": "galón"},
        )


@pytest.mark.asyncio
async def test_duration_rules_reject_useless_or_unbookable_shapes_with_typed_422(
    e2e_admin_conn: support.PgConnection,
    e2e_session_factory: SessionFactory,
) -> None:
    tenant = _seed_tenant(e2e_admin_conn)
    client, operations = _clients(e2e_session_factory, tenant)
    async with client, operations:
        party_id = await _authority(client, tenant)
        base: dict[str, object] = {
            "authority_party_id": str(party_id),
            "offering_key": f"rejected-{uuid4().hex[:10]}",
            "display_name": "Rejected",
        }
        for invalid in (
            {"bookable": True},
            {"bookable": False, "requestable": False},
            {"bookable": False, "requestable": True, "unit_label": "   "},
        ):
            response = await _post_offering(client, tenant, {**base, **invalid})
            assert response.status_code == 422, (invalid, response.text)
            assert response.json()["error"]["code"] == "invalid_catalog_input", response.text
        too_long = await _post_offering(
            client, tenant, {**base, "bookable": False, "unit_label": "x" * 41}
        )
        assert too_long.status_code == 422, too_long.text
        assert _count(e2e_admin_conn, tenant) == 0

        # A non-bookable, non-requestable offering with a duration keeps its prior meaning.
        legacy_shape = await _post_offering(
            client,
            tenant,
            {**base, "duration_minutes": 20, "bookable": False, "requestable": False},
        )
        assert legacy_shape.status_code == 201, legacy_shape.text


@pytest.mark.asyncio
async def test_existing_bookable_creation_and_replay_are_unchanged(
    e2e_admin_conn: support.PgConnection,
    e2e_session_factory: SessionFactory,
) -> None:
    tenant = _seed_tenant(e2e_admin_conn)
    client, operations = _clients(e2e_session_factory, tenant)
    async with client, operations:
        party_id = await _authority(client, tenant)
        body: dict[str, object] = {
            "authority_party_id": str(party_id),
            "offering_key": f"consulta-{uuid4().hex[:10]}",
            "display_name": "Consulta",
            "duration_minutes": 30,
            "bookable": True,
        }
        key = _key("bookable")
        created = await _post_offering(client, tenant, body, key=key)
        assert created.status_code == 201, created.text
        version_id = UUID(cast(str, created.json()["offering_version_id"]))
        assert _version_row(e2e_admin_conn, version_id) == (30, True, True, {})
        replay = await _post_offering(client, tenant, body, key=key)
        assert replay.status_code == 201, replay.text
        assert replay.json() == created.json()
