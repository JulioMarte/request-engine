"""The business's delivery settings over HTTP (N1 voice switch, N2 daily cap, N3 senders).

Protected contract: ``communications_delivery_settings_read|replace`` answer the defaults
(voice OFF, call delay 60, cap 5, no senders) at revision 0; a replacement is
revisioned (stale revision -> 409 with the current revision), idempotent by key,
validated (unknown purpose, a rule naming both a category and a purpose, a duplicate
rule -> 422 ``delivery_settings_invalid``) and requires the business Party's
``operations.manage_profile`` authority; the patient assistant has no such power.

Plausible defects: voice defaulting on (calls for businesses that never enabled them);
a lost update overwriting another person's settings; a sender rule for a purpose that
does not exist accepted and never matching; the assistant changing the business's
channels on its standing authority.
"""

from typing import Any, cast

import pytest
from httpx import ASGITransport, AsyncClient, Response
from psycopg import Connection

from request_engine.entrypoints.http.app import create_native_app
from request_engine.platform.db.session import SessionFactory

from .staff_delegation_support import build_staff_delegation_world, headers, ikey, native_authority

PgConnection = Connection[Any]
pytestmark = [pytest.mark.e2e, pytest.mark.postgres, pytest.mark.contract]
_SIGNING_KEY = b"delivery-settings-e2e-signing-key-v1-0123"


def _code(response: Response) -> str:
    return cast(str, response.json()["error"]["code"])


@pytest.mark.asyncio
async def test_delivery_settings_defaults_revision_validation_and_authority(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    conn = e2e_admin_conn
    authority_id = native_authority(conn)
    app = create_native_app(
        session_factory=e2e_session_factory,
        native_identity_authority_id=authority_id,
        appointment_option_signing_key=_SIGNING_KEY,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        world = await build_staff_delegation_world(
            client, conn, e2e_session_factory, authority_id=authority_id
        )
        org, owner = world.organization_id, world.owner_token
        party = {"authority_party_id": str(world.business_party_id)}
        path = "/v1/communications/delivery-settings"

        default = await client.get(path, headers=headers(owner, org), params=party)
        assert default.status_code == 200, default.text
        assert default.headers["Cache-Control"] == "no-store"
        assert default.json() == {
            "configured": False,
            "revision": 0,
            "channels": {
                "whatsapp": {"enabled": True},
                "sms": {"enabled": True},
                "email": {"enabled": True},
                "phone": {"enabled": True},
                "voice": {"enabled": False},
            },
            "attendance_call_after_minutes": 60,
            "daily_cap_per_person": 5,
            "senders": [],
        }

        body = {
            **party,
            "expected_revision": 0,
            "channels": {"voice": {"enabled": True}},
            "attendance_call_after_minutes": 45,
            "daily_cap_per_person": 3,
            "senders": [
                {"category": "billing", "sender_hint": "inbox:oficial"},
                {"purpose": "appointment_reminder", "sender_hint": "inbox:waha-1"},
            ],
        }
        key = ikey("settings")
        saved = await client.put(path, headers=headers(owner, org, key), json=body)
        assert saved.status_code == 200, saved.text
        view = saved.json()
        assert (view["configured"], view["revision"]) == (True, 1)
        assert view["channels"]["voice"] == {"enabled": True}
        assert (view["attendance_call_after_minutes"], view["daily_cap_per_person"]) == (45, 3)
        assert view["senders"] == [
            {"category": "billing", "purpose": None, "sender_hint": "inbox:oficial"},
            {"category": None, "purpose": "appointment_reminder", "sender_hint": "inbox:waha-1"},
        ]
        replay = await client.put(path, headers=headers(owner, org, key), json=body)
        assert replay.status_code == 200 and replay.json() == view

        stale = await client.put(path, headers=headers(owner, org, ikey("stale")), json=body)
        assert (stale.status_code, _code(stale)) == (409, "revision_conflict")
        assert stale.json()["error"]["details"]["current_revision"] == 1

        for senders in (
            [{"purpose": "no_such_purpose", "sender_hint": "x"}],
            [{"category": "billing", "purpose": "payment_overdue", "sender_hint": "x"}],
            [
                {"category": "billing", "sender_hint": "x"},
                {"category": "billing", "sender_hint": "y"},
            ],
        ):
            bad = await client.put(
                path,
                headers=headers(owner, org, ikey("bad")),
                json={**party, "expected_revision": 1, "senders": senders},
            )
            assert (bad.status_code, _code(bad)) == (422, "delivery_settings_invalid"), bad.text

        bare = await client.put(
            path,
            headers=headers(world.agent_token, org, ikey("agent")),
            json={**body, "expected_revision": 1},
        )
        assert bare.status_code == 403, bare.text
        current = await client.get(path, headers=headers(owner, org), params=party)
        assert current.json() == view  # nothing above changed it
