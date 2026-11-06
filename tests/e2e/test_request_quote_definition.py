"""Multi-line quotes go through Requests with the ``request_quote`` definition.

Protected guarantee: INV-AUTHORITY-001 (Requests requester authority) for the quote
flow of ``request-engine-agent/docs/diseno-secretaria-y-cotizaciones.md`` §2.

What this proves, so the agent does not rely on an assumption: the documented input
schema is accepted by the engine's schema subset and validates a real quote payload; an
AGENT with ``requests.submit`` + ``requests.read_definitions`` but without
``requests.party_override`` is refused for a customer requester (there is no holder
authority path for Requests yet); with the override it submits idempotently and a
malformed line is rejected. The definition row is a precondition (staff create it
with ``request_definition_create``).
"""

import json
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext, PrincipalKind

from .operational_support import PgConnection
from .tenant_sandbox import client_with_actors, seed_tenant_sandbox

pytestmark = [pytest.mark.postgres, pytest.mark.e2e, pytest.mark.contract]

REQUEST_QUOTE_INPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["lineas"],
    "additionalProperties": False,
    "properties": {
        "lineas": {
            "type": "array",
            "minItems": 1,
            "maxItems": 100,
            "items": {
                "type": "object",
                "required": ["descripcion", "cantidad"],
                "additionalProperties": False,
                "properties": {
                    "offering_key": {"type": "string", "minLength": 1, "maxLength": 160},
                    "descripcion": {"type": "string", "minLength": 1, "maxLength": 300},
                    "unidad": {"type": "string", "minLength": 1, "maxLength": 40},
                    "cantidad": {"type": "number", "exclusiveMinimum": 0},
                    "precio_unitario": {"type": "number", "minimum": 0},
                    "total_linea": {"type": "number", "minimum": 0},
                },
            },
        },
        "subtotal": {"type": "number", "minimum": 0},
        "impuesto": {"type": "number", "minimum": 0},
        "total": {"type": "number", "minimum": 0},
        "moneda": {"type": "string", "minLength": 3, "maxLength": 3},
        "nota": {"type": "string", "maxLength": 1000},
    },
}
CUSTOMER, OTHER = "+18095550111", "+18095550222"
QUOTE = {
    "lineas": [
        {
            "offering_key": "pintura-blanca-galon",
            "descripcion": "Pintura blanca",
            "unidad": "galón",
            "cantidad": 3,
            "precio_unitario": 1250,
            "total_linea": 3750,
        },
        {"descripcion": 'Tornillo de 3/8" galvanizado', "cantidad": 50},
    ],
    "subtotal": 3750,
    "moneda": "DOP",
}


@pytest.mark.asyncio
async def test_agent_submits_a_request_quote_only_with_the_party_override(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    sandbox = seed_tenant_sandbox(e2e_admin_conn, "quotes")
    definition = e2e_admin_conn.execute(
        "INSERT INTO request_engine.request_definitions (organization_id, request_key, "
        "display_name, active) VALUES (%s, 'request_quote', 'Cotización', true) RETURNING id",
        (sandbox.organization_id,),
    ).fetchone()
    assert definition is not None
    e2e_admin_conn.execute(
        "INSERT INTO request_engine.request_definition_versions (organization_id, "
        "request_definition_id, version, input_schema, result_schema) "
        'VALUES (%s, %s, 1, %s::jsonb, \'{"type": "object"}\'::jsonb)',
        (sandbox.organization_id, definition[0], json.dumps(REQUEST_QUOTE_INPUT_SCHEMA)),
    )
    agent_id = e2e_admin_conn.execute(
        "INSERT INTO request_engine.principals (organization_id, principal_kind, "
        "external_subject) VALUES (%s, 'agent', %s) RETURNING id",
        (sandbox.organization_id, f"quotes-{uuid4().hex}"),
    ).fetchone()
    assert agent_id is not None
    # Standing grant as agent_manage_authority stores it; definition reads recheck it.
    e2e_admin_conn.execute(
        "INSERT INTO request_engine.principal_authority_grants (organization_id, principal_id, "
        "principal_plane, authority_plane, capability_key, granted_by_principal_id, "
        "provenance_kind, provenance_reference) VALUES (%s, %s, 'tenant', 'operational', "
        "'requests.read_definitions', %s, 'operator', 'quote test grant')",
        (sandbox.organization_id, agent_id[0], agent_id[0]),
    )
    base = frozenset({"requests.submit", "requests.read_definitions"})

    def actor(capabilities: frozenset[str]) -> ActorContext:
        return ActorContext(
            organization_id=sandbox.organization_id,
            principal_id=cast(UUID, agent_id[0]),
            capabilities=capabilities,
            principal_kind=PrincipalKind.AGENT,
        )

    e2e_admin_conn.execute(
        "INSERT INTO request_engine.party_contact_points (organization_id, party_id, channel, "
        "normalized_value, verified, source_kind) VALUES (%s, %s, 'whatsapp', %s, true, "
        "'operator')",
        (sandbox.organization_id, sandbox.party_id, CUSTOMER),
    )
    actors = {
        "plain": actor(base),
        "override": actor(base | {"requests.party_override"}),
        "attest": actor(base | {"channels.attest_inbound_contact"}),
    }

    async with client_with_actors(e2e_session_factory, actors) as client:

        async def submit(
            token: str, payload: dict[str, Any], key: str, contact: str | None = None
        ) -> Any:
            headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": key}
            if contact is not None:
                headers["X-RE-Inbound-Contact"] = f"whatsapp:{contact}"
            return await client.post(
                "/v1/requests/definitions/request_quote/submit",
                json={
                    "definition_version": 1,
                    "payload": payload,
                    "requester_party_id": str(sandbox.party_id),
                },
                headers=headers,
            )

        listed = await client.get(
            "/v1/request-definitions", headers={"Authorization": "Bearer plain"}
        )
        assert listed.status_code == 200, listed.text
        assert "request_quote" in listed.text

        refused = await submit("plain", QUOTE, f"q-{uuid4().hex}")
        assert refused.status_code == 403, refused.text

        # E8: from the customer's own WhatsApp number no override is needed; another
        # number (the requester's number of somebody else) gets nothing.
        foreign = await submit("attest", QUOTE, f"q-{uuid4().hex}", contact=OTHER)
        assert foreign.status_code == 403, foreign.text
        holder_key = f"q-{uuid4().hex}"
        by_holder = await submit("attest", QUOTE, holder_key, contact=CUSTOMER)
        assert by_holder.status_code == 201, by_holder.text
        audit = e2e_admin_conn.execute(
            "SELECT details FROM request_engine.audit_records WHERE command_name = "
            "'requests.submit' AND aggregate_id = %s",
            (UUID(by_holder.json()["request"]["id"]),),
        ).fetchone()
        assert audit is not None and "holder_contact" in json.dumps(audit[0])

        key = f"q-{uuid4().hex}"
        submitted = await submit("override", QUOTE, key)
        assert submitted.status_code == 201, submitted.text
        replay = await submit("override", QUOTE, key)
        assert replay.json()["request"]["id"] == submitted.json()["request"]["id"]
        bad = await submit(
            "override", {"lineas": [{"descripcion": "Brocha", "cantidad": 0}]}, f"q-{uuid4().hex}"
        )
        assert bad.status_code == 422, bad.text

    stored = e2e_admin_conn.execute(
        "SELECT count(*), max(payload->'lineas'->0->>'unidad') FROM request_engine.requests "
        "WHERE organization_id = %s",
        (sandbox.organization_id,),
    ).fetchone()
    assert stored == (2, "galón")
