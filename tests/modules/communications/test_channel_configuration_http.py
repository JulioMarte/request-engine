import json
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from request_engine.modules.communications.api.channel_policy_router import (
    create_channel_policy_router,
)
from request_engine.modules.communications.application.queries.channel_configuration import (
    ChannelConfiguration,
)
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import CapabilityRequired

_CONTRACT = Path(__file__).resolve().parents[3] / "docs/contracts/notification-purposes.json"


@pytest.mark.asyncio
async def test_channel_configuration_is_typed_and_closes_filters_before_reader() -> None:
    current = ActorContext(
        organization_id=uuid4(),
        principal_id=uuid4(),
        capabilities=frozenset({"communications.read_configuration"}),
    )
    reader = AsyncMock()
    reader.read_configuration.return_value = ChannelConfiguration(
        "appointment_confirmation", False, 0, None, None
    )

    class Resolver:
        async def resolve_actor(self, request: object) -> ActorContext:
            return current

    app = FastAPI()
    app.include_router(
        create_channel_policy_router(
            handler=AsyncMock(),
            actor_resolver=Resolver(),
            reader=reader,
        )
    )
    path = "/v1/communications/channel-policies/appointment_confirmation"
    params = {"authority_party_id": str(uuid4())}
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        result = await client.get(path, params=params)
        assert result.status_code == 200
        assert result.headers["Cache-Control"] == "no-store"
        assert result.json() == {
            "purpose": "appointment_confirmation",
            "configured": False,
            "revision": 0,
            "enabled": None,
            "channel_policy": None,
        }
        query = reader.read_configuration.call_args.args[0]
        assert query.organization_id == current.organization_id
        reader.reset_mock()
        invalid = await client.get(path, params={**params, "organization_id": str(uuid4())})
        assert invalid.status_code == 422
        reader.read_configuration.assert_not_called()
    operation = app.openapi()["paths"][path.replace("appointment_confirmation", "{purpose}")]["get"]
    assert operation["x-request-engine-kind"] == "query"
    assert operation["x-request-engine-idempotency"] == "none"


@pytest.mark.asyncio
async def test_purpose_catalog_read_requires_the_configuration_read_capability() -> None:
    """``communications_purposes_list`` serves the committed catalog contract and is
    refused without ``communications.read_configuration``; the purpose path accepts the
    payment purposes the stale pre-N0 list rejected."""

    granted = ActorContext(
        organization_id=uuid4(),
        principal_id=uuid4(),
        capabilities=frozenset({"communications.read_configuration"}),
    )
    current = {"actor": granted}

    class Resolver:
        async def resolve_actor(self, request: object) -> ActorContext:
            return current["actor"]

    reader = AsyncMock()
    reader.read_configuration.return_value = ChannelConfiguration(
        "payment_overdue", False, 0, None, None
    )
    app = FastAPI()
    app.include_router(
        create_channel_policy_router(handler=AsyncMock(), actor_resolver=Resolver(), reader=reader)
    )
    committed = json.loads(_CONTRACT.read_text(encoding="utf-8"))
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        listed = await client.get("/v1/communications/purposes")
        assert listed.status_code == 200, listed.text
        assert listed.headers["Cache-Control"] == "no-store"
        assert listed.json() == {
            "schema_version": committed["schema_version"],
            "purposes": committed["purposes"],
        }
        payment = await client.get(
            "/v1/communications/channel-policies/payment_overdue",
            params={"authority_party_id": str(uuid4())},
        )
        assert payment.status_code == 200
        unknown = await client.get(
            "/v1/communications/channel-policies/marketing_blast",
            params={"authority_party_id": str(uuid4())},
        )
        assert unknown.status_code == 422
        current["actor"] = ActorContext(
            organization_id=granted.organization_id,
            principal_id=granted.principal_id,
            capabilities=frozenset(),
        )
        with pytest.raises(CapabilityRequired):
            await client.get("/v1/communications/purposes")
    operation = app.openapi()["paths"]["/v1/communications/purposes"]["get"]
    assert operation["operationId"] == "communications_purposes_list"
    assert operation["x-request-engine-kind"] == "query"
