"""INV-STAFF-ACTION-PROOF-001 / INV-STAFF-INVITATION-ROLE-001 over the native HTTP app (ADR 0023).

The owner signs in with a password, registers a real software passkey through the API
and approves staff changes with action-bound passkey proofs. Plausible defects caught:
staff authority usable from a stale session, a proof reusable, transferable to another
change or session, usable after expiry or without user verification, a mismatched
attempt consuming the proof, the proof not counting as fresh authentication, and the
audit not recording the approval. Direct SQL only ages sessions/proofs (time passing)
and reads authoritative state.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID, uuid4

import pytest
from fido2.utils import websafe_decode
from httpx import ASGITransport, AsyncClient
from software_webauthn_authenticator import SoftwareAuthenticator

from request_engine.entrypoints.http.app import create_native_app
from request_engine.entrypoints.http.native_runtime import build_native_auth_runtime
from request_engine.modules.tenancy.application.commands.native_platform_provisioning import (
    NATIVE_INITIAL_CONTROLLER_POLICY,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_auth import issue_opaque_token, parse_opaque_token
from request_engine.platform.security.webauthn import WebAuthnPolicy

from .native_provisioning_support import (
    PgConnection,
    login,
    principal_revision,
    tenant_headers,
    uuid_row,
)

pytestmark = [pytest.mark.e2e, pytest.mark.postgres, pytest.mark.security, pytest.mark.adversarial]
_ORIGIN = "https://localhost"
_SIGNING_KEY = b"staff-action-proof-e2e-signing-key-v1"
_PASSWORD = "owner-action-proof-e2e-password-1"


def _provision_root(conn: PgConnection, *, authority_id: UUID, identity_id: UUID) -> UUID:
    provisioner = uuid_row(
        conn,
        "INSERT INTO request_engine.principals(principal_plane,principal_kind,external_subject) "
        "VALUES('platform','human',%s) RETURNING id",
        (f"action-proof-platform-{uuid4().hex}",),
    )
    conn.execute(
        "INSERT INTO request_engine.principal_authority_grants(principal_id,principal_plane,"
        "authority_plane,capability_key,delegable,provenance_kind,provenance_reference) "
        "VALUES(%s,'platform','platform','organization.provision',false,'trust_bootstrap',%s)",
        (provisioner, f"action-proof-root:{uuid4().hex}"),
    )
    organization_id = uuid4()
    with conn.transaction():
        conn.execute(
            "SELECT set_config('request_engine.authenticated_principal_id',%s,true),"
            "set_config('request_engine.authority_revision',%s,true)",
            (str(provisioner), str(principal_revision(conn, provisioner))),
        )
        conn.execute("SET LOCAL ROLE request_platform_control")
        conn.execute(
            "SELECT request_platform.select_initial_controller_policy(%s)",
            (NATIVE_INITIAL_CONTROLLER_POLICY,),
        )
        conn.execute(
            "SELECT * FROM request_platform.provision_native_organization_root("
            "%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                organization_id,
                f"action-proof-{organization_id.hex}",
                "Clinica Aprobaciones",
                uuid4(),
                uuid4(),
                authority_id,
                identity_id,
                f"action-proof-root:{uuid4().hex}",
            ),
        )
    return organization_id


def _stale_session(conn: PgConnection, identity_id: UUID) -> str:
    """A genuinely stale password session (credential proof ten minutes old).

    Session timestamps are immutable backwards (session guard), so staleness is a
    session created in the past, like the identity-link freshness proof.
    """

    token = issue_opaque_token()
    conn.execute(
        "INSERT INTO request_engine.native_sessions (id, native_identity_id,"
        " password_credential_id, token_digest, token_fingerprint, session_epoch, created_at,"
        " expires_at) SELECT %s, i.id, c.id, %s, %s, i.session_epoch,"
        " clock_timestamp() - interval '10 minutes', clock_timestamp() + interval '1 hour'"
        " FROM request_engine.native_identities i JOIN request_engine.native_credentials c"
        " ON c.native_identity_id = i.id AND c.kind = 'password' AND c.status = 'active'"
        " WHERE i.id = %s LIMIT 1",
        (token.token_id, token.digest, token.fingerprint, identity_id),
    )
    return token.raw_token


def _error(response: Any) -> str:
    return str(response.json()["error"]["code"])


class _Approver:
    def __init__(
        self,
        client: AsyncClient,
        authenticator: SoftwareAuthenticator,
        organization_id: UUID,
    ) -> None:
        self._client = client
        self._authenticator = authenticator
        self._organization_id = organization_id

    async def proof(
        self, token: str, action: Mapping[str, Any], *, user_verified: bool = True
    ) -> Any:
        headers = tenant_headers(token=token, organization_id=self._organization_id)
        options = await self._client.post(
            "/auth/native/sessions/current/webauthn/action-options",
            headers=headers,
            json={"organization_id": str(self._organization_id), "action": dict(action)},
        )
        assert options.status_code == 200, options.text
        assert options.headers["cache-control"] == "no-store"
        challenge = websafe_decode(options.json()["public_key"]["challenge"])
        # The authenticator signs the action digest itself (nonce || digest).
        assert challenge[32:].hex() == options.json()["action_digest"]
        credential = self._authenticator.authentication_credential(
            challenge=challenge, user_verified=user_verified
        )
        return await self._client.post(
            "/auth/native/sessions/current/webauthn/action-proofs",
            headers={"Authorization": f"Bearer {token}"},
            json={"credential": credential},
        )


@pytest.mark.asyncio
async def test_staff_changes_need_freshness_or_a_proof_of_exactly_that_change(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    conn = e2e_admin_conn
    authority_id = uuid_row(
        conn,
        "INSERT INTO request_engine.identity_authorities(kind,issuer_or_environment) "
        "VALUES('native',%s) RETURNING id",
        (f"action-proof-e2e-{uuid4().hex}",),
    )
    owner = await build_native_auth_runtime(e2e_session_factory).service.enroll_password_identity(
        identity_authority_id=authority_id,
        login_handle=f"owner-{uuid4().hex}@example.test",
        password=_PASSWORD,
    )
    organization_id = _provision_root(
        conn, authority_id=authority_id, identity_id=owner.native_identity_id
    )
    app = create_native_app(
        session_factory=e2e_session_factory,
        native_identity_authority_id=authority_id,
        appointment_option_signing_key=_SIGNING_KEY,
        webauthn_policy=WebAuthnPolicy(
            rp_id="localhost", rp_name="Request Engine", allowed_origins=frozenset({_ORIGIN})
        ),
        webauthn_decoy_key=b"d" * 64,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        token = await login(client, login_handle=owner.login_handle, password=_PASSWORD)
        bearer = {"Authorization": f"Bearer {token}"}
        options = await client.post(
            "/auth/native/sessions/current/webauthn/registration-options", headers=bearer
        )
        assert options.status_code == 200, options.text
        public_key = options.json()["public_key"]
        authenticator = SoftwareAuthenticator(rp_id="localhost", origin=_ORIGIN)
        registered = await client.post(
            "/auth/native/sessions/current/webauthn/registrations",
            headers=bearer,
            json={
                "credential": authenticator.registration_credential(
                    challenge=websafe_decode(public_key["challenge"]), public_key=public_key
                )
            },
        )
        assert registered.status_code == 201, registered.text
        approver = _Approver(client, authenticator, organization_id)

        current = {"token": token}

        def owner_headers(key: str | None = None, *, session: str | None = None) -> dict[str, str]:
            return tenant_headers(
                token=session or current["token"],
                organization_id=organization_id,
                idempotency_key=key,
            )

        # A fresh session invites by phone, without email, with a role (no proof needed).
        invited = await client.post(
            "/v1/staff/invitations",
            headers=owner_headers(f"invite-{uuid4().hex}"),
            json={
                "delivery": "link",
                "recipient_phone_e164": "+18095550142",
                "intended_capabilities": ["staff.read"],
                "provenance_reference": "whatsapp: agregar recepcionista",
            },
        )
        assert invited.status_code == 201, invited.text
        member_handle = f"recepcion-{uuid4().hex}@example.test"
        enrolled = await client.post(
            "/auth/native/identities",
            json={"login_handle": member_handle, "password": "member-action-proof-pw-1"},
        )
        assert enrolled.status_code == 201, enrolled.text
        member_token = await login(
            client, login_handle=member_handle, password="member-action-proof-pw-1"
        )
        accepted = await client.post(
            f"/v1/staff/invitations/{invited.json()['invitation_id']}:accept",
            headers={"Authorization": f"Bearer {member_token}"},
            json={"token": invited.json()["acceptance_token"]},
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["capabilities_outcome"] == "applied"
        membership_id = accepted.json()["membership_id"]
        member = UUID(accepted.json()["principal_id"])
        revision = principal_revision(conn, member)

        def authority(capabilities: list[str], rev: int) -> dict[str, Any]:
            return {
                "expected_authority_revision": rev,
                "desired_capabilities": capabilities,
                "provenance_reference": "aprobado con llave de acceso",
            }

        authority_path = f"/v1/staff/members/{membership_id}/authority"
        wanted = ["agent.provision", "staff.read"]
        action = {
            "kind": "staff.manage_authority",
            "membership_id": membership_id,
            "expected_authority_revision": revision,
            "desired_capabilities": list(reversed(wanted)),
        }

        # Stale session, no proof: refused before any effect.
        # A stale session (proof older than five minutes) cannot change authority.
        token = current["token"] = _stale_session(conn, owner.native_identity_id)
        stale = await client.put(
            authority_path,
            headers=owner_headers(f"s-{uuid4().hex}"),
            json=authority(wanted, revision),
        )
        assert stale.status_code == 403 and _error(stale) == "reauthentication_required"
        stale_invite = await client.post(
            "/v1/staff/invitations",
            headers=owner_headers(f"s-{uuid4().hex}"),
            json={"delivery": "link", "provenance_reference": "stale"},
        )
        assert _error(stale_invite) == "reauthentication_required"
        assert principal_revision(conn, member) == revision

        # A proof without user verification is not issued.
        no_uv = await approver.proof(token, action, user_verified=False)
        assert no_uv.status_code == 401, no_uv.text

        issued = await approver.proof(token, action)
        assert issued.status_code == 201, issued.text
        assert issued.headers["cache-control"] == "no-store"
        proof = issued.json()["action_proof"]
        assert proof not in str(
            conn.execute(
                "SELECT row_to_json(p)::text FROM request_engine.webauthn_action_proofs p"
                " WHERE organization_id = %s",
                (organization_id,),
            ).fetchall()
        )
        # A completed proof refreshes the session like a phishing-resistant step-up.
        assert conn.execute(
            "SELECT last_authenticated_at > clock_timestamp() - interval '1 minute',"
            " authentication_assurance FROM request_engine.native_sessions WHERE id = %s",
            (parse_opaque_token(token).token_id,),
        ).fetchone() == (True, "phishing_resistant")
        mismatch = await client.put(
            authority_path,
            headers={**owner_headers(f"m-{uuid4().hex}"), "X-RE-Action-Proof": proof},
            json=authority(["staff.read"], revision),
        )
        assert mismatch.status_code == 403 and _error(mismatch) == "action_proof_mismatch"
        assert principal_revision(conn, member) == revision
        approved = await client.put(
            authority_path,
            headers={**owner_headers(f"a-{uuid4().hex}"), "X-RE-Action-Proof": proof},
            json=authority(wanted, revision),
        )
        assert approved.status_code == 200, approved.text
        new_revision = int(approved.json()["authority_revision"])
        assert {
            row[0]
            for row in conn.execute(
                "SELECT capability_key FROM request_engine.principal_authority_grants"
                " WHERE principal_id=%s AND status='active'",
                (member,),
            ).fetchall()
        } == set(wanted)
        audit = conn.execute(
            "SELECT details->>'approval', details->>'action_proof_id',"
            " details->>'action_proof_credential_hash' FROM request_engine.audit_records"
            " WHERE aggregate_id=%s AND command_name='staff.manage_authority'",
            (UUID(membership_id),),
        ).fetchall()
        assert audit == [("action_proof", str(parse_opaque_token(proof).token_id), audit[0][2])]
        assert audit[0][2] is not None and len(audit[0][2]) == 64

        reused = await client.put(
            authority_path,
            headers={**owner_headers(f"r-{uuid4().hex}"), "X-RE-Action-Proof": proof},
            json=authority(wanted, new_revision),
        )
        assert reused.status_code == 403 and _error(reused) == "action_proof_invalid"

        # A proof belongs to the session that produced it.
        other_session = await login(client, login_handle=owner.login_handle, password=_PASSWORD)
        narrow = {**action, "expected_authority_revision": new_revision}
        narrow["desired_capabilities"] = ["staff.read"]
        foreign = (await approver.proof(token, narrow)).json()["action_proof"]
        moved = await client.put(
            authority_path,
            headers={
                **owner_headers(f"o-{uuid4().hex}", session=other_session),
                "X-RE-Action-Proof": foreign,
            },
            json=authority(["staff.read"], new_revision),
        )
        assert moved.status_code == 403 and _error(moved) == "action_proof_invalid"

        # An expired proof is refused (time passing simulated on the proof row).
        expiring = (await approver.proof(token, narrow)).json()["action_proof"]
        conn.execute(
            "UPDATE request_engine.webauthn_action_proofs SET"
            " issued_at = clock_timestamp() - interval '200 seconds',"
            " proof_expires_at = clock_timestamp() - interval '100 seconds' WHERE id = %s",
            (parse_opaque_token(expiring).token_id,),
        )
        expired = await client.put(
            authority_path,
            headers={**owner_headers(f"e-{uuid4().hex}"), "X-RE-Action-Proof": expiring},
            json=authority(["staff.read"], new_revision),
        )
        assert expired.status_code == 403 and _error(expired) == "action_proof_invalid"
        assert principal_revision(conn, member) == new_revision

        # The invitation path consumes its own proof with the invitation.
        invite_body = {
            "delivery": "link",
            "recipient_phone_e164": "+18095550177",
            "intended_capabilities": ["staff.read"],
            "provenance_reference": "aprobado por WhatsApp",
        }
        invite_proof = (
            await approver.proof(token, {"kind": "staff.invite", **invite_body})
        ).json()["action_proof"]
        proven_invite = await client.post(
            "/v1/staff/invitations",
            headers={**owner_headers(f"i-{uuid4().hex}"), "X-RE-Action-Proof": invite_proof},
            json=invite_body,
        )
        assert proven_invite.status_code == 201, proven_invite.text
        assert conn.execute(
            "SELECT details->>'approval' FROM request_engine.audit_records WHERE aggregate_id=%s"
            " AND command_name='staff.invitation.create'",
            (UUID(proven_invite.json()["invitation_id"]),),
        ).fetchall() == [("action_proof",)]
