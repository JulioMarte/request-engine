"""Receivables and payment reminders end to end (E2, design cobros §5).

Protected guarantee: INV-RECEIVABLE-001 (idempotent ingestion by external_ref; the
customer resolves only to an existing Party of the business, exactly one match, else
unresolved and never reminded; payment links only on authorized https domains; the plan
is 3 days before / on the day / once 3 days late at 09:00 local by default, one
Communications notification occurrence whose steps keep the task identity; paid,
cancelled, re-planned or opted-out stops every reminder not yet sent, including an
already written pending task; the holder sees only their own pending amounts; staff
settle with receivables.manage, the agent only under a staff delegation; an integration
never reaches another business).

Plausible defects this proof catches: a replay creating a second plan or revision; a
lookup creating or guessing a Party (ambiguous phone); a payment link on any domain; a
reminder written after the amount was paid; a holder read leaking another patient's or
an unresolved debt; the patient assistant settling debts on its standing authority; an
integration key reading or writing another tenant. The owner, staff, agent and
integration act through the real native HTTP stack on the restricted runtime login; the
worker steps run the real adapters the worker composes. Patients and their possession-
verified numbers are SQL prerequisites (no journey here creates them).
"""

from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient, Response
from psycopg import Connection

from request_engine.entrypoints.http.app import create_native_app
from request_engine.modules.communications.adapters.db.notification_scheduler import (
    NotificationStepFire,
)
from request_engine.modules.communications.adapters.db.preference_store import (
    PostgresCommunicationPreferences,
    PostgresPreferenceCheck,
)
from request_engine.modules.receivables.adapters.db.receivable_due_check import (
    PostgresReceivableDueCheck,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.scheduling.postgres import ScheduledActionLease

from .agent_policy_support import provision_agent_policy
from .native_provisioning_support import workload_authority
from .staff_delegation_support import (
    AGENT_POLICY,
    RECEPCION,
    StaffDelegationWorld,
    build_staff_delegation_world,
    delegation_id_for,
    headers,
    ikey,
    native_authority,
    principal_revision,
    replace_staff_authority,
)

PgConnection = Connection[Any]
pytestmark = [pytest.mark.e2e, pytest.mark.postgres, pytest.mark.security, pytest.mark.invariant]
_SIGNING_KEY = b"receivables-e2e-signing-key-v1-0123456789"
_POLICY = "tenant-controller-v18"
_ZONE = ZoneInfo("America/Santo_Domingo")
_RECEPCION = (*RECEPCION, "receivables.read", "receivables.manage")
_RENDER_KEYS = {
    "concept",
    "amount",
    "currency",
    "due_date",
    "payment_url",
    "patient_name",
    "receivable_id",
    "timezone",
}


def _code(response: Response) -> str:
    return cast(str, response.json()["error"]["code"])


def seeded_patient(
    conn: PgConnection,
    org: UUID,
    staff: UUID,
    name: str,
    phone: str,
    cedula: str | None = None,
    *,
    possessed: bool = True,
) -> UUID:
    row = conn.execute(
        "INSERT INTO request_engine.parties (organization_id, party_kind, display_name, "
        "source_kind) VALUES (%s, 'person', %s, 'operator') RETURNING id",
        (org, name),
    ).fetchone()
    assert row is not None
    party = cast(UUID, row[0])
    if possessed:
        conn.execute(
            "INSERT INTO request_engine.party_contact_points (organization_id, party_id, "
            "channel, normalized_value, verified, source_kind, possession_verified_at, "
            "possession_method, possession_verified_by_principal_id, possession_provenance) "
            "VALUES (%s, %s, 'whatsapp', %s, true, 'operator', clock_timestamp(), "
            "'staff_attested', %s, 'cédula vista')",
            (org, party, phone, staff),
        )
    else:  # a number written on a second record, never possession-verified
        conn.execute(
            "INSERT INTO request_engine.party_contact_points (organization_id, party_id, "
            "channel, normalized_value, verified, source_kind) "
            "VALUES (%s, %s, 'whatsapp', %s, false, 'operator')",
            (org, party, phone),
        )
    if cedula is not None:
        conn.execute(
            "INSERT INTO request_engine.party_identity_documents (organization_id, party_id, "
            "kind, normalized_value, authority, source_kind, created_by_principal_id) "
            "VALUES (%s, %s, 'cedula', %s, 'DO:JCE', 'operator', %s)",
            (org, party, cedula, staff),
        )
    return party


async def billing_integration(
    client: AsyncClient, conn: PgConnection, world: StaffDelegationWorld
) -> str:
    owner, org = world.owner_token, world.organization_id
    provisioned = await client.post(
        "/v1/integrations",
        headers=headers(owner, org, ikey("integration")),
        json={
            "identity_authority_id": str(workload_authority(conn)),
            "credential_expires_at": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
            "provenance_reference": "receivables-e2e-billing-system",
        },
    )
    assert provisioned.status_code == 201, provisioned.text
    principal_id = UUID(provisioned.json()["principal_id"])
    assigned = await client.put(
        f"/v1/integrations/{principal_id}/authority",
        headers=headers(owner, org, ikey("integration-authority")),
        json={
            "expected_authority_revision": principal_revision(conn, principal_id),
            "desired_capabilities": ["receivables.ingest"],
            "provenance_reference": "receivables-e2e-billing-authority",
        },
    )
    assert assigned.status_code == 200, assigned.text
    activated = await client.put(
        f"/v1/integrations/{principal_id}/status",
        headers=headers(owner, org, ikey("integration-activate")),
        json={
            "expected_revision": principal_revision(conn, principal_id),
            "target_status": "active",
            "provenance_reference": "receivables-e2e-billing-activate",
        },
    )
    assert activated.status_code == 200, activated.text
    return cast(str, provisioned.json()["workload_token"])


async def holder_agent(
    client: AsyncClient, conn: PgConnection, world: StaffDelegationWorld
) -> None:
    """The patient assistant's standing authority: read own amounts for the sender."""

    org = world.organization_id
    standing = ["channels.attest_inbound_contact", "receivables.read_own"]
    assigned = await client.put(
        f"/v1/agents/{world.agent_id}/authority",
        headers=headers(world.owner_token, org, ikey("agent-authority")),
        json={
            "expected_authority_revision": principal_revision(conn, world.agent_id),
            "desired_capabilities": standing,
            "provenance_reference": "receivables-e2e-agent-authority",
        },
    )
    assert assigned.status_code == 200, assigned.text
    await provision_agent_policy(
        client,
        controller_headers=headers(world.owner_token, org),
        agent_principal_id=world.agent_id,
        allowed_capabilities=sorted(
            {*AGENT_POLICY, *standing, "receivables.read", "receivables.manage"}
        ),
        risk_ceiling="external_commitment",
        max_mutations_per_minute=200,
    )


def _body(customer: dict[str, str], **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "customer": customer,
        "amount": "1500.00",
        "currency": "DOP",
        "concept": "Consulta del 3 de noviembre",
        "due_date": (date.today() + timedelta(days=10)).isoformat(),
        "status": "pending",
        "payment_url": "https://cobros.pagos-rd.example/r/abc",
    }
    body.update(overrides)
    return body


def _local_nine(day: date) -> datetime:
    return datetime.combine(day, time(9, 0), tzinfo=_ZONE).astimezone(UTC)


def _arrive(conn: PgConnection, step_id: str) -> ScheduledActionLease:
    """The step's moment arrives: its fire action is leased by a worker (SQL stands in
    for the clock and the claim loop; the handler under test is the real one)."""

    conn.execute(
        "UPDATE request_engine.notification_steps SET due_at = clock_timestamp() "
        "- interval '1 minute' WHERE id = %s",
        (UUID(step_id),),
    )
    claim = uuid4()
    row = conn.execute(
        "UPDATE request_engine.scheduled_actions SET status = 'leased', claim_token = %s, "
        "lease_until = clock_timestamp() + interval '5 minutes', attempt_count = 1 "
        "WHERE owner_module = 'communications' AND subject_id = %s "
        "RETURNING id, organization_id, payload",
        (claim, UUID(step_id)),
    ).fetchone()
    assert row is not None
    return ScheduledActionLease(
        id=row[0],
        organization_id=row[1],
        claim_token=claim,
        owner_module="communications",
        action_type="notification_step.fire",
        action_version=1,
        subject_kind="NotificationStep",
        subject_id=UUID(step_id),
        payload=cast(dict[str, object], row[2]),
        attempt_count=1,
        lease_until=datetime.now(UTC) + timedelta(minutes=5),
    )


def _step_ids(conn: PgConnection, receivable_id: str, status: str) -> list[str]:
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT s.id FROM request_engine.notification_steps s "
            "JOIN request_engine.notification_occurrences o ON o.id = s.occurrence_id "
            "WHERE o.source_kind = 'Receivable' AND o.source_id = %s AND s.status = %s "
            "ORDER BY s.due_at",
            (UUID(receivable_id), status),
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_ingest_plan_remind_and_stop_on_paid(  # noqa: PLR0915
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
        org, owner = world.organization_id, world.owner_token
        ana = seeded_patient(conn, org, world.owner_id, "Ana Pérez", "+18095550101", "00112345678")
        pedro = seeded_patient(conn, org, world.owner_id, "Pedro Gómez", "+18095550102")
        twin_a = seeded_patient(conn, org, world.owner_id, "Gemelo A", "+18095550199")
        seeded_patient(conn, org, world.owner_id, "Gemelo B", "+18095550199", possessed=False)
        billing = await billing_integration(client, conn, world)
        await holder_agent(client, conn, world)

        # The owner authorizes the payment domain (the default authorizes none).
        policy = await client.get("/v1/receivables/reminder-policy", headers=headers(owner, org))
        assert policy.status_code == 200, policy.text
        assert policy.json()["revision"] == 0 and policy.json()["days_before"] == 3
        configured = await client.put(
            "/v1/receivables/reminder-policy",
            headers=headers(owner, org, ikey("policy")),
            json={"expected_revision": 0, "allowed_payment_domains": ["pagos-rd.example"]},
        )
        assert configured.status_code == 200, configured.text
        assert configured.json()["effective_timezone"] == "America/Santo_Domingo"

        def put(ref: str, body: dict[str, object], token: str = billing) -> Any:
            return client.put(
                f"/v1/receivables/{ref}", headers=headers(token, org, ikey("ingest")), json=body
            )

        # Ingestion: resolved by phone, plan of three reminders at 09:00 local.
        body = _body({"phone": "+1 809-555-0101"})
        created = await put("FAC-2026-0001", body)
        assert created.status_code == 201, created.text
        receivable = created.json()
        assert (receivable["party_id"], receivable["resolution"]) == (str(ana), "phone")
        due = date.fromisoformat(cast(str, body["due_date"]))
        assert [
            (n["purpose"], datetime.fromisoformat(n["due_at"]))
            for n in receivable["planned_notices"]
        ] == [
            ("payment_due_soon", _local_nine(due - timedelta(days=3))),
            ("payment_due_today", _local_nine(due)),
            ("payment_overdue", _local_nine(due + timedelta(days=3))),
        ]
        # Same body again: nothing changes (no revision, no second plan).
        replay = await put("FAC-2026-0001", body)
        assert replay.status_code == 200, replay.text
        assert replay.headers["X-RE-Receivable-Changed"] == "false"
        assert replay.json()["revision"] == receivable["revision"]
        assert conn.execute(
            "SELECT count(*) FROM request_engine.scheduled_actions WHERE owner_module = "
            "'communications' AND action_type = 'notification_step.fire' "
            "AND organization_id = %s",
            (org,),
        ).fetchone() == (3,)

        # Links only on authorized https domains.
        for url in ("https://evil.example/pay", "http://cobros.pagos-rd.example/x"):
            bad = await put("FAC-2026-0009", _body({"phone": "+18095550101"}, payment_url=url))
            assert (bad.status_code, _code(bad)) == (422, "payment_url_not_allowed"), bad.text
        # Resolution: cédula; an unknown number and an ambiguous one stay unresolved.
        by_cedula = await put("FAC-2026-0002", _body({"cedula": "001-1234567-8"}))
        assert by_cedula.json()["resolution"] == "cedula"
        unknown = await put("FAC-2026-0003", _body({"phone": "+18095559999"}))
        ambiguous = await put("FAC-2026-0004", _body({"phone": "+18095550199"}))
        for response in (unknown, ambiguous):
            assert response.status_code == 201, response.text
            assert response.json()["resolution"] == "unresolved"
            assert response.json()["party_id"] is None
            assert response.json()["planned_notices"] == []
        assert conn.execute(
            "SELECT count(*) FROM request_engine.parties WHERE organization_id = %s", (org,)
        ).fetchone() == (5,)  # business Party + 4 patients: no Party was created
        pedro_debt = await put("FAC-2026-0005", _body({"party_id": str(pedro)}))
        assert pedro_debt.json()["resolution"] == "party_id"
        assert twin_a  # (the twins share a number on purpose)

        # The worker sends the first reminder: one task, the agreed render_context.
        sender = NotificationStepFire(
            e2e_session_factory,
            {"Receivable": PostgresReceivableDueCheck(PostgresCommunicationPreferences())},
            preference_check=PostgresPreferenceCheck(),
        )
        first, second, _ = _step_ids(conn, receivable["receivable_id"], "planned")
        await sender.handle(_arrive(conn, first))
        await sender.handle(_arrive(conn, first))  # retry: same task
        assert _step_ids(conn, receivable["receivable_id"], "created") == [first]
        # Same task identity as before the scheduler (source and dedupe per notice).
        assert conn.execute(
            "SELECT source_id, dedupe_key, template_key, expires_at - %s::timestamptz "
            "FROM request_engine.communication_tasks WHERE source_kind = 'ReceivableNotice' "
            "AND organization_id = %s",
            (_local_nine(due - timedelta(days=3)), org),
        ).fetchone() == (
            UUID(first),
            f"receivable-notice:{first}:v1",
            "payment_due_soon",
            timedelta(days=1),
        )
        tasks = conn.execute(
            "SELECT purpose, recipient_party_id, render_context, status FROM "
            "request_engine.communication_tasks WHERE source_kind = 'ReceivableNotice' "
            "AND organization_id = %s",
            (org,),
        ).fetchall()
        assert len(tasks) == 1
        purpose, recipient, context, task_status = tasks[0]
        assert (purpose, recipient, task_status) == ("payment_due_soon", ana, "pending")
        assert set(context) == _RENDER_KEYS
        assert context["amount"] == "1500.00" and context["currency"] == "DOP"
        assert context["patient_name"] == "Ana Pérez"
        assert context["payment_url"] == "https://cobros.pagos-rd.example/r/abc"
        assert context["due_date"] == due.isoformat()

        # The holder (through the assistant) sees only their own pending amounts.
        async def mine(number: str | None) -> Response:
            extra = {} if number is None else {"X-RE-Inbound-Contact": f"whatsapp:{number}"}
            return await client.get(
                "/v1/receivables/mine", headers={**headers(world.agent_token, org), **extra}
            )

        ana_view = await mine("+18095550101")
        assert ana_view.status_code == 200, ana_view.text
        assert (
            sorted(item["concept"] for item in ana_view.json())
            == ["Consulta del 3 de noviembre"] * 2
        )
        assert {item["receivable_id"] for item in ana_view.json()} == {
            receivable["receivable_id"],
            by_cedula.json()["receivable_id"],
        }
        assert set(ana_view.json()[0]) == {
            "receivable_id",
            "concept",
            "amount",
            "currency",
            "due_date",
            "payment_url",
            "overdue",
        }
        assert [i["receivable_id"] for i in (await mine("+18095550102")).json()] == [
            pedro_debt.json()["receivable_id"]
        ]
        assert (await mine("+18095559999")).json() == []
        assert (await mine(None)).status_code == 400
        # The assistant on its own authority neither lists nor settles.
        for attempt in (
            await client.get("/v1/receivables", headers=headers(world.agent_token, org)),
            await client.post(
                f"/v1/receivables/{pedro_debt.json()['receivable_id']}/mark-paid",
                headers=headers(world.agent_token, org, ikey("agent-paid")),
                json={"expected_revision": pedro_debt.json()["revision"]},
            ),
        ):
            assert attempt.status_code == 403, attempt.text

        # Paid by the billing system: every reminder ahead stops, the written task too.
        paid = await put("FAC-2026-0001", {**body, "status": "paid"})
        assert paid.status_code == 200, paid.text
        assert paid.json()["status"] == "paid" and paid.json()["planned_notices"] == []
        assert _step_ids(conn, receivable["receivable_id"], "planned") == []
        # Stopped in the payment's own transaction: no outbox round trip is needed.
        assert conn.execute(
            "SELECT status FROM request_engine.communication_tasks WHERE source_id = %s",
            (UUID(first),),
        ).fetchone() == ("cancelled",)
        assert conn.execute(
            "SELECT status FROM request_engine.scheduled_actions WHERE subject_id = %s",
            (UUID(second),),
        ).fetchone() == ("cancelled",)
        assert conn.execute(
            "SELECT status, stop_reason FROM request_engine.notification_occurrences "
            "WHERE source_id = %s AND generation = %s",
            (UUID(receivable["receivable_id"]), str(receivable["revision"])),
        ).fetchone() == ("stopped", "not_pending")
        await sender.handle(_arrive(conn, second))  # a racing lease: nothing is written
        assert conn.execute(
            "SELECT count(*) FROM request_engine.communication_tasks WHERE source_kind = "
            "'ReceivableNotice' AND organization_id = %s",
            (org,),
        ).fetchone() == (1,)

        # Staff: the receptionist lists and settles; the agent only under her delegation.
        await replace_staff_authority(
            client,
            conn,
            owner=owner,
            organization_id=org,
            membership_id=world.recepcion_membership_id,
            principal_id=world.recepcion_id,
            capabilities=_RECEPCION,
        )
        listed = await client.get(
            "/v1/receivables",
            headers=headers(world.recepcion_token, org),
            params={"status": "pending", "unresolved": "true"},
        )
        assert listed.status_code == 200, listed.text
        assert {i["external_ref"] for i in listed.json()["items"]} == {
            "FAC-2026-0003",
            "FAC-2026-0004",
        }
        delegation = await delegation_id_for(
            client,
            world,
            token=world.recepcion_token,
            capabilities=("receivables.read", "receivables.manage"),
        )
        pedro_id = pedro_debt.json()["receivable_id"]
        settled = await client.post(
            f"/v1/receivables/{pedro_id}/mark-paid",
            headers=headers(world.agent_token, org, ikey("rec-paid"), delegation_id=delegation),
            json={"expected_revision": pedro_debt.json()["revision"], "note": "pagó en caja"},
        )
        assert settled.status_code == 200, settled.text
        assert (settled.json()["status"], settled.json()["status_source"]) == ("paid", "staff")
        again = await client.post(
            f"/v1/receivables/{pedro_id}/cancel",
            headers=headers(world.recepcion_token, org, ikey("rec-cancel")),
            json={"expected_revision": settled.json()["revision"]},
        )
        assert (again.status_code, _code(again)) == (409, "receivable_not_pending")
        audited = conn.execute(
            "SELECT actor_principal_id, correlation_data->>'delegator_principal_id' FROM "
            "request_engine.audit_records WHERE command_name = 'receivables.mark_paid' "
            "AND aggregate_id = %s",
            (UUID(pedro_id),),
        ).fetchall()
        assert audited == [(world.agent_id, str(world.recepcion_id))]

        # Opt-out: Ana asked for no payment reminders; her pending plan stops.
        cedula_debt = by_cedula.json()["receivable_id"]
        assert _step_ids(conn, cedula_debt, "planned")
        opted = await client.put(
            f"/v1/receivables/reminder-opt-outs/{ana}",
            headers=headers(world.recepcion_token, org, ikey("opt-out")),
            json={"opted_out": True},
        )
        assert opted.status_code == 200, opted.text
        assert _step_ids(conn, cedula_debt, "planned") == []


@pytest.mark.asyncio
async def test_an_integration_never_reaches_another_business(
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
        first = await build_staff_delegation_world(
            client, conn, e2e_session_factory, authority_id=authority_id, policy=_POLICY
        )
        second = await build_staff_delegation_world(
            client, conn, e2e_session_factory, authority_id=authority_id, policy=_POLICY
        )
        seeded_patient(conn, second.organization_id, second.owner_id, "Ajena", "+18095550111")
        billing = await billing_integration(client, conn, first)
        body = _body({"phone": "+18095550111"}, payment_url=None)
        foreign = await client.put(
            "/v1/receivables/FAC-X-1",
            headers=headers(billing, second.organization_id, ikey("x")),
            json=body,
        )
        assert foreign.status_code in {401, 403}, foreign.text
        own = await client.put(
            "/v1/receivables/FAC-X-1",
            headers=headers(billing, first.organization_id, ikey("x")),
            json=body,
        )
        # The other business's patient is not this business's customer.
        assert own.status_code == 201, own.text
        assert own.json()["resolution"] == "unresolved"
        read = await client.get("/v1/receivables", headers=headers(billing, first.organization_id))
        assert (read.status_code, _code(read)) == (403, "capability_required")
        assert conn.execute(
            "SELECT count(*) FROM request_engine.receivables WHERE organization_id = %s",
            (second.organization_id,),
        ).fetchone() == (0,)
