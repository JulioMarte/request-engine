from __future__ import annotations

from typing import cast

import pytest
from fastapi import Request

from request_engine.entrypoints.http.app import create_app
from request_engine.entrypoints.http.security import AuthenticationRequired
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.capabilities import capability_definition
from request_engine.platform.security.context import ActorContext

from .http_surface_contract_support import (
    expected_operation_id,
    header_parameters,
    operation_contract,
)
from .http_surface_current import PUBLIC_HTTP_OPERATIONS, operation_keys
from .operational_http_surface import operational_keys

# Public, principal-less operations authenticated by a one-time link token in the body (T3,
# migration 0021). Not in PUBLIC_HTTP_OPERATIONS: they never answer 401; every unusable
# token is one 404 (proved by tests/e2e/test_party_intake_links_http.py).
_LINK_TOKEN_OPERATIONS = frozenset(
    {
        ("POST", "/v1/party-intake-links:read"),
        ("POST", "/v1/party-intake-links:submit"),
    }
)

_HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "options", "head"})
_SIGNING_KEY = b"request-engine-e2e-contract-signing-key"
_DISCOVERY_OPERATIONS = frozenset(
    {
        "capabilities.list",
        "operation_catalog.list_authorized",
    }
)
# Authorized per topic by existing owner read capabilities (ADR 0020).
_TOPIC_AUTHORIZED_OPERATIONS = frozenset({"changes.stream"})


class RejectAllResolver:
    async def resolve_actor(self, request: Request) -> ActorContext:
        del request
        raise AuthenticationRequired


def _public_operations(openapi: dict[str, object]) -> frozenset[tuple[str, str]]:
    paths_value = openapi.get("paths")
    assert isinstance(paths_value, dict)
    paths = cast(dict[str, object], paths_value)
    operations: set[tuple[str, str]] = set()
    for path, path_item_value in paths.items():
        assert isinstance(path_item_value, dict)
        path_item = cast(dict[str, object], path_item_value)
        if not path.startswith("/v1/"):
            continue
        for method in path_item:
            if method.lower() in _HTTP_METHODS:
                operations.add((method.upper(), path))
    return frozenset(operations)


def _app(e2e_session_factory: SessionFactory):
    return create_app(
        session_factory=e2e_session_factory,
        actor_resolver=RejectAllResolver(),
        appointment_option_signing_key=_SIGNING_KEY,
    )


@pytest.mark.asyncio
@pytest.mark.e2e
@pytest.mark.postgres
async def test_public_http_surface_cannot_grow_without_e2e_classification(
    e2e_session_factory: SessionFactory,
) -> None:
    # The single-app composition mounts the business surface and the operational
    # configuration surface; each is classified by its own registry.
    assert _public_operations(_app(e2e_session_factory).openapi()) == (
        operation_keys() | operational_keys() | _LINK_TOKEN_OPERATIONS
    )


@pytest.mark.asyncio
@pytest.mark.e2e
@pytest.mark.postgres
async def test_link_token_operations_declare_their_authentication_and_no_capability(
    e2e_session_factory: SessionFactory,
) -> None:
    openapi = cast(dict[str, object], _app(e2e_session_factory).openapi())
    for method, path in _LINK_TOKEN_OPERATIONS:
        contract = operation_contract(openapi, path=path, method=method)
        assert contract["x-request-engine-authentication"] == "intake-link-token"
        assert contract["x-request-engine-owner"] == "tenancy"
        assert "x-request-engine-capability" not in contract
        assert "security" not in contract


@pytest.mark.asyncio
@pytest.mark.e2e
@pytest.mark.postgres
async def test_idempotency_registry_matches_required_openapi_headers(
    e2e_session_factory: SessionFactory,
) -> None:
    openapi = cast(dict[str, object], _app(e2e_session_factory).openapi())
    for operation in PUBLIC_HTTP_OPERATIONS:
        contract = operation_contract(
            openapi, path=operation.path_template, method=operation.method
        )
        headers = header_parameters(contract)
        if operation.idempotency_required:
            assert headers.get("idempotency-key") is True, operation.name
        else:
            assert "idempotency-key" not in headers, operation.name


@pytest.mark.asyncio
@pytest.mark.e2e
@pytest.mark.postgres
async def test_public_openapi_metadata_matches_frozen_capability_contract(
    e2e_session_factory: SessionFactory,
) -> None:
    openapi = cast(dict[str, object], _app(e2e_session_factory).openapi())
    operation_ids: set[str] = set()
    for operation in PUBLIC_HTTP_OPERATIONS:
        contract = operation_contract(
            openapi, path=operation.path_template, method=operation.method
        )
        operation_id = contract["operationId"]
        assert isinstance(operation_id, str)
        assert operation_id not in operation_ids, operation_id
        operation_ids.add(operation_id)

        if operation.name in _TOPIC_AUTHORIZED_OPERATIONS:
            topics = contract["x-request-engine-topic-capabilities"]
            assert isinstance(topics, dict) and topics
            for capability in cast(dict[str, str], topics).values():
                assert capability_definition(capability) is not None, capability
            assert contract["x-request-engine-operation-id"] == operation_id
            assert "x-request-engine-tool-name" not in contract
            continue
        if operation.capability is None:
            assert operation.name in _DISCOVERY_OPERATIONS
            assert contract["x-request-engine-discovery"] is True
            continue

        definition = capability_definition(operation.capability)
        assert definition is not None
        assert operation_id == expected_operation_id(operation.name, definition)
        assert contract["x-request-engine-operation-id"] == operation_id
        owner = contract["x-request-engine-owner"]
        assert isinstance(owner, str) and owner
        assert contract["x-request-engine-capability"] == definition.key
        assert contract["x-request-engine-schema-version"] == definition.schema_version
        assert contract["x-request-engine-kind"] == definition.kind.value
        assert contract["x-request-engine-idempotency"] == definition.idempotency.value
        assert contract["x-request-engine-expected-revision"] == definition.revision.value
        assert contract["x-request-engine-exposure"] == definition.exposure.value
        if definition.party_scope is None:
            assert "x-request-engine-party-scope" not in contract
        else:
            assert contract["x-request-engine-party-scope"] == definition.party_scope
        if definition.override_capability is None:
            assert "x-request-engine-override-capability" not in contract
        else:
            assert (
                contract["x-request-engine-override-capability"] == definition.override_capability
            )


@pytest.mark.e2e
@pytest.mark.postgres
def test_public_http_operation_registry_has_complete_test_metadata() -> None:
    names = [operation.name for operation in PUBLIC_HTTP_OPERATIONS]
    keys = [operation.operation_key for operation in PUBLIC_HTTP_OPERATIONS]
    assert len(names) == len(set(names))
    assert len(keys) == len(set(keys))
    discovery = {
        operation.name for operation in PUBLIC_HTTP_OPERATIONS if operation.capability is None
    }
    assert discovery == _DISCOVERY_OPERATIONS | _TOPIC_AUTHORIZED_OPERATIONS
    for operation in PUBLIC_HTTP_OPERATIONS:
        assert operation.probe.path.startswith("/v1/")
        if operation.mutates:
            # Resource PATCH commands have the same required network idempotency
            # as semantic POST/PUT commands; method shape does not bypass it.
            assert operation.method in {"POST", "PUT", "PATCH"}
            assert operation.idempotency_required
        else:
            # A read-only operation never requires idempotency; a semantic query
            # custom method may legitimately be a POST (for example :inspect).
            assert not operation.idempotency_required
            assert operation.method in {"GET", "POST", "PUT"}
