"""A person's notification preferences end to end (N2, INV-COMMUNICATION-PREFERENCE-001).

Protected guarantee: the patient opts out of a category by chat through the assistant
with the holder's own authority (``X-RE-Inbound-Contact``; only the Parties the sender
currently is; consent source ``patient_chat`` with the sender as evidence); transactional
notices can never be switched off; staff read and record a client's choice (the agent
only under a staff delegation); the receivables opt-out is recorded as the client's
billing preference; a refused category cancels a task before its first send and a
refused channel leaves the ladder, while transactional tasks are untouched.

Plausible defects this proof catches: the assistant recording an opt-out for a number
that is not the client's; the assistant reading or writing another client's choices on
its standing authority; a transactional opt-out accepted; a receivables opt-out that the
communications layer never sees; a refused reminder still dispatched; a business-change
notice suppressed by a reminders opt-out. Owner, staff and agent act through the real
native HTTP stack on the restricted runtime login; dispatch runs the real
``prepare_dispatch``. Patients, their possession-verified numbers and the pending tasks
dispatch picks up are SQL prerequisites.
"""

from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response
from psycopg import Connection

from request_engine.entrypoints.http.app import create_native_app
from request_engine.modules.communications.adapters.db.delivery_store import prepare_dispatch
from request_engine.platform.db.session import SessionFactory, tenant_transaction

from .agent_policy_support import provision_agent_policy
from .staff_delegation_support import (
    AGENT_POLICY,
    RECEPCION,
    build_staff_delegation_world,
    delegation_id_for,
    headers,
    ikey,
    native_authority,
    principal_revision,
    replace_staff_authority,
)

PgConnection = Connection[Any]
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.postgres,
    pytest.mark.security,
    pytest.mark.invariant,
    pytest.mark.adversarial,
]
_SIGNING_KEY = b"preferences-e2e-signing-key-v1-0123456789"
_POLICY = "tenant-controller-v19"
_STAFF = (*RECEPCION, "communications.preferences_read", "communications.preferences_manage")
ANA, PEDRO, STRANGER = "+18095550301", "+18095550302", "+18095550399"


def _code(response: Response) -> str:
    return cast(str, response.json()["error"]["code"])


def _patient(conn: PgConnection, org: UUID, staff: UUID, name: str, phone: str) -> UUID:
    row = conn.execute(
        "INSERT INTO request_engine.parties (organization_id, party_kind, display_name, "
        "source_kind) VALUES (%s, 'person', %s, 'operator') RETURNING id",
        (org, name),
    ).fetchone()
    assert row is not None
    party = cast(UUID, row[0])
    conn.execute(
        "INSERT INTO request_engine.party_contact_points (organization_id, party_id, "
        "channel, normalized_value, verified, source_kind, possession_verified_at, "
        "possession_method, possession_verified_by_principal_id, possession_provenance) "
        "VALUES (%s, %s, 'whatsapp', %s, true, 'operator', clock_timestamp(), "
        "'staff_attested', %s, 'cédula vista')",
        (org, party, phone, staff),
    )
    conn.execute(
        "INSERT INTO request_engine.party_contact_points (organization_id, party_id, "
        "channel, normalized_value, verified, source_kind) "
        "VALUES (%s, %s, 'email', %s, true, 'operator')",
        (org, party, f"{name.split()[0].lower()}@example.com"),
    )
    return party


def _pending_task(conn: PgConnection, org: UUID, party: UUID, purpose: str) -> UUID:
    row = conn.execute(
        "INSERT INTO request_engine.communication_tasks (organization_id, recipient_party_id, "
        "purpose, channel_policy, template_key, template_version, render_context, dedupe_key) "
        "VALUES (%s, %s, %s, %s::jsonb, %s, 1, '{}'::jsonb, %s) RETURNING id",
        (
            org,
            party,
            purpose,
            '{"channels": ["whatsapp", "email"]}',
            purpose,
            f"prefs-proof:{uuid4()}",
        ),
    ).fetchone()
    assert row is not None
    return cast(UUID, row[0])


async def _prepare(sessions: SessionFactory, org: UUID, task: UUID) -> Any:
    async with tenant_transaction(sessions, org) as session:
        return await prepare_dispatch(
            session,
            organization_id=org,
            communication_task_id=task,
            configured_provider_keys=("webhook",),
        )


@pytest.mark.asyncio
async def test_opt_out_by_chat_staff_records_and_dispatch_honors_them(  # noqa: PLR0915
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
            client, conn, e2e_session_factory, authority_id=authority_id, policy=_POLICY
        )
        org, owner, agent = world.organization_id, world.owner_token, world.agent_token
        ana = _patient(conn, org, world.owner_id, "Ana Pérez", ANA)
        pedro = _patient(conn, org, world.owner_id, "Pedro Gómez", PEDRO)

        # The patient assistant's standing authority: only the holder's own preferences.
        standing = [
            "channels.attest_inbound_contact",
            "communications.preferences_read_own",
            "communications.preferences_set_own",
        ]
        assigned = await client.put(
            f"/v1/agents/{world.agent_id}/authority",
            headers=headers(owner, org, ikey("agent-authority")),
            json={
                "expected_authority_revision": principal_revision(conn, world.agent_id),
                "desired_capabilities": standing,
                "provenance_reference": "preferences-e2e-agent-authority",
            },
        )
        assert assigned.status_code == 200, assigned.text
        await provision_agent_policy(
            client,
            controller_headers=headers(owner, org),
            agent_principal_id=world.agent_id,
            allowed_capabilities=sorted(
                {
                    *AGENT_POLICY,
                    *standing,
                    "communications.preferences_read",
                    "communications.preferences_manage",
                }
            ),
            risk_ceiling="external_commitment",
            max_mutations_per_minute=200,
        )

        def as_holder(phone: str | None, key: str | None = None) -> dict[str, str]:
            extra = {"X-RE-Inbound-Contact": f"whatsapp:{phone}"} if phone else {}
            return {**headers(agent, org, key), **extra}

        # «No me manden avisos de pago» by WhatsApp from Ana's own number.
        body = {"opted_in": False, "evidence": "wamid.OPTOUT1"}
        key = ikey("ana-billing")
        said = await client.put(
            "/v1/communications/preferences/mine/billing", headers=as_holder(ANA, key), json=body
        )
        assert said.status_code == 200, said.text
        (mine,) = said.json()["parties"]
        assert mine["party_id"] == str(ana)
        billing = {c["category"]: c for c in mine["categories"]}["billing"]
        assert billing["receives"] is False
        (choice,) = billing["choices"]
        assert (choice["channel"], choice["opted_in"], choice["consent_source"]) == (
            "*",
            False,
            "patient_chat",
        )
        assert choice["evidence"] == f"whatsapp:{ANA} wamid.OPTOUT1"
        again = await client.put(
            "/v1/communications/preferences/mine/billing", headers=as_holder(ANA, key), json=body
        )
        assert again.status_code == 200 and again.json() == said.json()  # replay
        conflict = await client.put(
            "/v1/communications/preferences/mine/billing",
            headers=as_holder(ANA, key),
            json={"opted_in": True},
        )
        assert conflict.status_code == 409, conflict.text  # same key, another body

        # Transactional notices cannot be switched off; the header is mandatory; a
        # number that is nobody's here records nothing.
        refused = await client.put(
            "/v1/communications/preferences/mine/transactional",
            headers=as_holder(ANA, ikey("tx")),
            json={"opted_in": False},
        )
        assert (refused.status_code, _code(refused)) == (422, "preference_category_not_switchable")
        missing = await client.put(
            "/v1/communications/preferences/mine/billing",
            headers=as_holder(None, ikey("nohdr")),
            json={"opted_in": False},
        )
        assert missing.status_code == 400, missing.text
        stranger = await client.put(
            "/v1/communications/preferences/mine/reminders",
            headers=as_holder(STRANGER, ikey("stranger")),
            json={"opted_in": False},
        )
        assert (stranger.status_code, _code(stranger)) == (404, "holder_not_found")
        read_mine = await client.get(
            "/v1/communications/preferences/mine", headers=as_holder(PEDRO)
        )
        assert read_mine.status_code == 200, read_mine.text
        (pedro_view,) = read_mine.json()["parties"]
        assert pedro_view["party_id"] == str(pedro)
        assert all(c["choices"] == [] for c in pedro_view["categories"])  # nothing of Ana

        # The assistant has no staff powers of its own.
        bare = await client.get(
            f"/v1/communications/parties/{ana}/preferences", headers=headers(agent, org)
        )
        assert (bare.status_code, _code(bare)) == (403, "capability_required")

        # The receptionist, through the assistant under her delegation, records Pedro's
        # «no recordatorios por WhatsApp» (email still allowed).
        await replace_staff_authority(
            client,
            conn,
            owner=owner,
            organization_id=org,
            membership_id=world.recepcion_membership_id,
            principal_id=world.recepcion_id,
            capabilities=_STAFF,
        )
        delegation = await delegation_id_for(
            client,
            world,
            token=world.recepcion_token,
            capabilities=("communications.preferences_read", "communications.preferences_manage"),
        )
        recorded = await client.put(
            f"/v1/communications/parties/{pedro}/preferences/reminders",
            headers=headers(agent, org, ikey("pedro-wa"), delegation_id=delegation),
            json={"opted_in": False, "channel": "whatsapp", "evidence": "llamó a recepción"},
        )
        assert recorded.status_code == 200, recorded.text
        reminders = {c["category"]: c for c in recorded.json()["categories"]}["reminders"]
        assert reminders["receives"] is True  # only one channel refused
        assert [(c["channel"], c["consent_source"]) for c in reminders["choices"]] == [
            ("whatsapp", "staff")
        ]
        unknown = await client.get(
            f"/v1/communications/parties/{uuid4()}/preferences",
            headers=headers(agent, org, delegation_id=delegation),
        )
        assert (unknown.status_code, _code(unknown)) == (404, "party_not_found")

        # The receivables opt-out (staff) is Pedro's billing preference now.
        opt_out = await client.put(
            f"/v1/receivables/reminder-opt-outs/{pedro}",
            headers=headers(owner, org, ikey("rcv-optout")),
            json={"opted_out": True},
        )
        assert opt_out.status_code == 200, opt_out.text
        staff_view = await client.get(
            f"/v1/communications/parties/{pedro}/preferences",
            headers=headers(agent, org, delegation_id=delegation),
        )
        assert staff_view.status_code == 200, staff_view.text
        pedro_billing = {c["category"]: c for c in staff_view.json()["categories"]}["billing"]
        assert pedro_billing["receives"] is False
        assert [(c["channel"], c["consent_source"]) for c in pedro_billing["choices"]] == [
            ("*", "staff")
        ]

    # Dispatch honors them: Ana's payment reminder is cancelled before any send; Pedro's
    # reminder goes by email only; Ana's business-change notice (transactional) goes.
    ana_payment = _pending_task(conn, org, ana, "payment_overdue")
    pedro_reminder = _pending_task(conn, org, pedro, "appointment_reminder")
    ana_change = _pending_task(conn, org, ana, "reservation_cancelled")
    work = await _prepare(e2e_session_factory, org, ana_payment)
    assert work.skip_reason == "recipient_opted_out"
    assert conn.execute(
        "SELECT t.status, (SELECT count(*) FROM request_engine.communication_deliveries d "
        "WHERE d.communication_task_id = t.id) FROM request_engine.communication_tasks t "
        "WHERE t.id = %s",
        (ana_payment,),
    ).fetchone() == ("cancelled", 0)
    pedro_work = await _prepare(e2e_session_factory, org, pedro_reminder)
    assert pedro_work.send_request is not None
    assert pedro_work.send_request.channel == "email"
    change_work = await _prepare(e2e_session_factory, org, ana_change)
    assert change_work.send_request is not None
    assert change_work.send_request.channel == "whatsapp"
