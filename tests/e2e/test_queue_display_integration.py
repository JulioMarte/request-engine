"""A business owner provisions a display-only integration for a waiting-room screen.

Protected guarantee: INV-QUEUE-DISPLAY-002 (the screen's engine credential is an
INTEGRATION Principal provisioned by a HUMAN owner of the business with ONLY
``queue.display_read``; it reads that business's queue display and nothing else, never
another business's queue, and rotation/revocation end the old bearer at once). The owner
needs no extra grant: ``tenant-controller-v21`` (migration 0061) gives the owner the
display read as delegable authority.

Plausible defects that must turn this red: the current owner policy without a delegable
``queue.display_read`` (provisioning would be 403 integration_governance_forbidden); the
display read also allowing the staff projection, a configuration command or the staff
change topic; the credential reading another organization's queue; a rotated or revoked
bearer still reading.

Execution boundary: the real native application (native login, workload bearer,
organization header) over ASGI on PostgreSQL 18. Preconditions (two organizations
provisioned through the platform primitive with the current owner policy, one queue
each, the workload identity authority) use the admin connection.
"""

from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from request_engine.entrypoints.http.app import create_native_app
from request_engine.entrypoints.http.native_runtime import build_native_auth_runtime
from request_engine.platform.db.session import SessionFactory

from .native_provisioning_support import PgConnection, workload_authority
from .staff_delegation_support import headers, login, native_authority, provision_v17_root

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.postgres,
    pytest.mark.security,
    pytest.mark.invariant,
    pytest.mark.adversarial,
]
_SIGNING_KEY = b"queue-display-integration-e2e-signing-key-01"
_POLICY = "tenant-controller-v21"


async def _owner(
    client: AsyncClient, conn: PgConnection, sessions: SessionFactory, authority: UUID
) -> tuple[UUID, str, UUID]:
    password = "display-owner-password-1"
    identity = await build_native_auth_runtime(sessions).service.enroll_password_identity(
        identity_authority_id=authority,
        login_handle=f"display-owner-{uuid4().hex}@example.test",
        password=password,
    )
    org, _, _ = provision_v17_root(
        conn,
        identity_authority_id=authority,
        native_identity_id=identity.native_identity_id,
        policy=_POLICY,
    )
    queue = cast(
        UUID,
        conn.execute(
            "INSERT INTO request_engine.service_queues (organization_id, queue_key, "
            "display_name, display_code, room_label) VALUES (%s, %s, 'Consulta', 'B', "
            "'Consultorio 3') RETURNING id",
            (org, f"consulta-{uuid4().hex}"),
        ).fetchone()[0],  # type: ignore[index]
    )
    return org, await login(client, identity.login_handle, password), queue


async def _authority_revision(client: AsyncClient, token: str, org: UUID, principal: str) -> int:
    response = await client.get(f"/v1/integrations/{principal}", headers=headers(token, org))
    assert response.status_code == 200, response.text
    return cast(int, response.json()["authority_revision"])


@pytest.mark.asyncio
async def test_owner_provisions_a_display_only_integration_that_reads_only_the_display(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    authority = native_authority(e2e_admin_conn)
    workload = workload_authority(e2e_admin_conn)
    app = create_native_app(
        session_factory=e2e_session_factory,
        native_identity_authority_id=authority,
        appointment_option_signing_key=_SIGNING_KEY,
    )
    expires = (datetime.now(UTC) + timedelta(days=90)).isoformat()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        org, owner, queue = await _owner(client, e2e_admin_conn, e2e_session_factory, authority)
        other_org, _, other_queue = await _owner(
            client, e2e_admin_conn, e2e_session_factory, authority
        )

        # 1. integration_provision: principal + one-time workload token (pending).
        provisioned = await client.post(
            "/v1/integrations",
            headers=headers(owner, org, f"display-provision-{uuid4().hex}"),
            json={
                "identity_authority_id": str(workload),
                "credential_expires_at": expires,
                "provenance_reference": "pantalla:sala-1",
            },
        )
        assert provisioned.status_code == 201, provisioned.text
        principal = cast(str, provisioned.json()["principal_id"])
        token = cast(str, provisioned.json()["workload_token"])

        # 2. integration_manage_authority: ONLY the display read.
        granted = await client.put(
            f"/v1/integrations/{principal}/authority",
            headers=headers(owner, org, f"display-authority-{uuid4().hex}"),
            json={
                "expected_authority_revision": provisioned.json()["authority_revision"],
                "desired_capabilities": ["queue.display_read"],
                "provenance_reference": "pantalla:sala-1",
            },
        )
        assert granted.status_code == 200, granted.text

        # 3. integration_activate_command: pending -> active.
        activated = await client.post(
            f"/v1/integrations/{principal}:activate",
            headers=headers(owner, org, f"display-activate-{uuid4().hex}"),
            json={
                "expected_revision": granted.json()["authority_revision"],
                "provenance_reference": "pantalla:sala-1",
            },
        )
        assert activated.status_code == 200, activated.text
        detail = await client.get(f"/v1/integrations/{principal}", headers=headers(owner, org))
        assert detail.json()["capabilities"] == ["queue.display_read"]
        assert detail.json()["status"] == "active"

        display = await client.get(f"/v1/queues/{queue}/display", headers=headers(token, org))
        assert display.status_code == 200, display.text
        assert (display.json()["display_code"], display.json()["room_label"]) == (
            "B",
            "Consultorio 3",
        )

        denied: list[tuple[str, str, dict[str, Any] | None]] = [
            ("GET", f"/v1/queues/{queue}/staff", None),
            ("GET", "/v1/changes/stream?topics=queue", None),
            (
                "PUT",
                f"/v1/queues/{queue}/display-settings",
                {
                    "authority_party_id": str(uuid4()),
                    "expected_revision": 1,
                    "resource_id": None,
                    "display_code": "C",
                    "room_label": None,
                    "ticket_numbering": "per_day",
                    "display_names": "short",
                },
            ),
        ]
        for method, path, body in denied:
            response = await client.request(
                method, path, headers=headers(token, org, uuid4().hex), json=body
            )
            assert response.status_code == 403, (path, response.text)
            assert response.json()["error"]["code"] == "capability_required", path
        foreign = await client.get(f"/v1/queues/{other_queue}/display", headers=headers(token, org))
        assert foreign.status_code == 404
        assert foreign.json()["error"]["code"] == "queue_not_found"
        cross = await client.get(
            f"/v1/queues/{other_queue}/display", headers=headers(token, other_org)
        )
        assert cross.status_code in (401, 403), cross.text
        assert e2e_admin_conn.execute(
            "SELECT array_agg(capability_key) FROM request_engine.principal_authority_grants "
            "WHERE principal_id = %s AND status = 'active'",
            (UUID(principal),),
        ).fetchone() == (["queue.display_read"],)

        # 4. integration_credential_rotate: the old bearer stops at once.
        rotated = await client.post(
            f"/v1/integrations/{principal}/credentials:rotate",
            headers=headers(owner, org, f"display-rotate-{uuid4().hex}"),
            json={
                "expected_revision": await _authority_revision(client, owner, org, principal),
                "credential_expires_at": expires,
                "provenance_reference": "pantalla:sala-1",
            },
        )
        assert rotated.status_code == 200, rotated.text
        old = await client.get(f"/v1/queues/{queue}/display", headers=headers(token, org))
        assert old.status_code == 401
        token = cast(str, rotated.json()["workload_token"])
        assert (
            await client.get(f"/v1/queues/{queue}/display", headers=headers(token, org))
        ).status_code == 200

        # 5. integration_revoke_command: the screen is removed for good.
        revoked = await client.post(
            f"/v1/integrations/{principal}:revoke",
            headers=headers(owner, org, f"display-revoke-{uuid4().hex}"),
            json={
                "expected_revision": await _authority_revision(client, owner, org, principal),
                "provenance_reference": "pantalla:sala-1:quitada",
            },
        )
        assert revoked.status_code == 200, revoked.text
        gone = await client.get(f"/v1/queues/{queue}/display", headers=headers(token, org))
        assert gone.status_code == 401
        assert gone.json()["error"]["code"] == "credential_invalid"
