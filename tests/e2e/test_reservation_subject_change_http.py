"""«Esta cita es de otra persona» (owner request 2026-11-11) over HTTP on PG 18.

Protected guarantees: INV-RESERVATION-SUBJECT-CHANGE-001 (staff move an appointment to
the right patient keeping time, claims, commitment and booked-by; the old patient's
answer, arrival estimate and reminders do not follow), INV-RESERVATION-BOOKED-BY-001,
INV-AUTHORITY-001.

Plausible defects that must turn this red:

* an AGENT (the assistant) able to re-assign whose appointment it is;
* the time, claims or booked-by provenance changing with the subject;
* the old patient's «sí, voy» still counting for the new patient, or the old patient
  still holding authority over the appointment (or the new one not getting it);
* a pending reminder still addressed to the old patient, or none re-planned for the new;
* a stale revision, a cancelled appointment, an inactive/foreign Party or the same
  subject accepted; a replay applying twice.

Execution boundary: the real application over ASGI with the least-privilege runtime role;
reminder re-planning through the Communications reconcile the worker runs for
``reservation.subject_changed.v1``. Preconditions use the admin connection; outcomes are
read back from authoritative rows.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from notification_steps import fire_steps

from request_engine.modules.booking.adapters.db.lifecycle_reader import (
    PostgresReservationLifecycleReader,
)
from request_engine.modules.communications.adapters.db.reservation_lifecycle_intent import (
    PostgresReservationLifecycleNotificationIntent,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext, PrincipalKind

from .operational_support import PgConnection
from .tenant_sandbox import client_with_actors, seed_tenant_sandbox

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.e2e,
    pytest.mark.contract,
    pytest.mark.invariant,
    pytest.mark.security,
]

STAFF = frozenset(
    {
        "appointments.find_slots",
        "appointments.book",
        "appointments.read",
        "appointments.subject_override",
        "appointments.change_subject",
    }
)
AGENT = frozenset(
    {
        "appointments.find_slots",
        "appointments.book",
        "appointments.read",
        "appointments.cancel",
        "appointments.confirm_attendance",
        "appointments.change_subject",  # even granted, the engine refuses an AGENT
        "channels.attest_inbound_contact",
    }
)
PEDRO_PHONE, ANA_PHONE = "+18095550611", "+18095550622"
DAY = datetime(2030, 1, 7, 13, 0, tzinfo=UTC)


def _id(conn: PgConnection, sql: str, params: tuple[object, ...]) -> UUID:
    row = conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
    assert row is not None
    return cast(UUID, row[0])


def _h(token: str, contact: str | None = None, key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if contact is not None:
        headers["X-RE-Inbound-Contact"] = f"whatsapp:{contact}"
    headers["Idempotency-Key"] = key or uuid4().hex
    return headers


@pytest.mark.asyncio
async def test_staff_move_an_appointment_to_the_right_patient(
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    conn = e2e_admin_conn
    sandbox = seed_tenant_sandbox(conn, "subject-change")
    org = sandbox.organization_id
    # Reminders one day before, by WhatsApp (catalog's policy ledger, as the panel
    # writes it): the re-planning must follow the patient.
    conn.execute(
        "INSERT INTO request_engine.offering_version_booking_policies (organization_id, "
        "offering_version_id, revision, booking_policy) VALUES (%s, %s, 1, %s::jsonb)",
        (
            org,
            sandbox.offering_version_id,
            json.dumps(
                {
                    "slot_step_minutes": 30,
                    "communications": {
                        "reminders_before_minutes": [1440],
                        "channel_policy": {"channels": ["whatsapp"]},
                    },
                }
            ),
        ),
    )
    agent_id = _id(
        conn,
        "INSERT INTO request_engine.principals (organization_id, principal_kind, "
        "external_subject) VALUES (%s, 'agent', %s) RETURNING id",
        (org, f"agent-{uuid4().hex}"),
    )
    staff_id = _id(
        conn,
        "INSERT INTO request_engine.principals (organization_id, principal_kind, "
        "external_subject) VALUES (%s, 'human', %s) RETURNING id",
        (org, f"staff-{uuid4().hex}"),
    )

    def party(name: str, phone: str | None) -> UUID:
        party_id = _id(
            conn,
            "INSERT INTO request_engine.parties (organization_id, party_kind, display_name, "
            "source_kind) VALUES (%s, 'person', %s, 'operator') RETURNING id",
            (org, name),
        )
        if phone is not None:
            conn.execute(
                "INSERT INTO request_engine.party_contact_points (organization_id, party_id, "
                "channel, normalized_value, verified, source_kind, possession_verified_at, "
                "possession_method, possession_verified_by_principal_id, "
                "possession_provenance) VALUES (%s, %s, 'whatsapp', %s, true, 'operator', "
                "clock_timestamp(), 'staff_attested', %s, 'cédula vista')",
                (org, party_id, phone, staff_id),
            )
        return party_id

    # Pedro wrote from his own number and the assistant booked under Pedro; the visit is
    # really for Ana (his wife, her own number). A third Party is inactive.
    pedro = party("Pedro Gómez", PEDRO_PHONE)
    ana = party("Ana Gómez", ANA_PHONE)
    gone = party("Ficha borrada", None)
    conn.execute("UPDATE request_engine.parties SET active = false WHERE id = %s", (gone,))

    def actor(caps: frozenset[str], kind: PrincipalKind, pid: UUID) -> ActorContext:
        return ActorContext(
            organization_id=org, principal_id=pid, capabilities=caps, principal_kind=kind
        )

    actors = {
        "staff": actor(STAFF, PrincipalKind.HUMAN, staff_id),
        "agent": actor(AGENT, PrincipalKind.AGENT, agent_id),
    }
    async with client_with_actors(e2e_session_factory, actors) as client:
        slots = await client.get(
            "/v1/appointments/slots",
            params={
                "offering_version_id": str(sandbox.offering_version_id),
                "location_id": str(sandbox.location_id),
                "window_start": DAY.isoformat(),
                "window_end": (DAY + timedelta(hours=4)).isoformat(),
            },
            headers={"Authorization": "Bearer agent"},
        )
        assert slots.status_code == 200, slots.text
        options = slots.json()
        booked = await client.post(
            "/v1/appointments",
            json={"option_id": options[0]["option_id"], "subject_party_id": str(pedro)},
            headers=_h("agent", PEDRO_PHONE),
        )
        assert booked.status_code == 201, booked.text
        reservation = booked.json()
        rid = reservation["id"]
        # Pedro already answered «sí, voy».
        answered = await client.post(
            f"/v1/appointments/{rid}/attendance",
            json={"response": "accepted", "expected_revision": reservation["revision"]},
            headers=_h("agent", PEDRO_PHONE),
        )
        assert answered.status_code == 200, answered.text
        assert answered.json()["response_status"] == "accepted"
        before = conn.execute(
            "SELECT lower(during), upper(during), booked_by_contact_value, revision "
            "FROM request_engine.reservations WHERE id = %s",
            (UUID(rid),),
        ).fetchone()
        assert before is not None
        claims_before = conn.execute(
            "SELECT resource_id, during FROM request_engine.capacity_claims "
            "WHERE reservation_id = %s AND status = 'active' ORDER BY resource_id",
            (UUID(rid),),
        ).fetchall()
        lifecycle = PostgresReservationLifecycleReader(e2e_session_factory)
        intent = PostgresReservationLifecycleNotificationIntent(e2e_session_factory)
        snapshot = await lifecycle.get_lifecycle_snapshot(org, UUID(rid))
        assert snapshot is not None
        await intent.reconcile_reservation_notifications(snapshot, source_event_id=uuid4())
        await fire_steps(conn, e2e_session_factory, org, rid, "appointment_reminder")
        assert conn.execute(
            "SELECT recipient_party_id FROM request_engine.communication_tasks "
            "WHERE source_id = %s AND purpose = 'appointment_reminder' AND status = 'pending'",
            (UUID(rid),),
        ).fetchall() == [(pedro,)]

        body: dict[str, Any] = {
            "subject_party_id": str(ana),
            "expected_revision": before[3],
            "reason": "Pedro reservó para su esposa",
        }
        # The assistant never re-assigns whose appointment it is.
        refused = await client.post(
            f"/v1/appointments/{rid}/change-subject", json=body, headers=_h("agent")
        )
        assert refused.status_code == 403, refused.text
        assert refused.json()["error"]["code"] == "human_staff_required"
        # Wrong or unusable targets.
        for target, code, status in (
            (gone, "party_not_found", 404),
            (uuid4(), "party_not_found", 404),
            (pedro, "reservation_not_changeable", 409),
        ):
            bad = await client.post(
                f"/v1/appointments/{rid}/change-subject",
                json={**body, "subject_party_id": str(target)},
                headers=_h("staff"),
            )
            assert (bad.status_code, bad.json()["error"]["code"]) == (status, code), bad.text
        stale = await client.post(
            f"/v1/appointments/{rid}/change-subject",
            json={**body, "expected_revision": before[3] + 7},
            headers=_h("staff"),
        )
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "revision_conflict"

        key = uuid4().hex
        moved = await client.post(
            f"/v1/appointments/{rid}/change-subject", json=body, headers=_h("staff", key=key)
        )
        assert moved.status_code == 200, moved.text
        assert moved.json()["subject_party_id"] == str(ana)
        assert moved.json()["revision"] == before[3] + 1
        # A replay returns the same answer and changes nothing more.
        replay = await client.post(
            f"/v1/appointments/{rid}/change-subject", json=body, headers=_h("staff", key=key)
        )
        assert replay.status_code == 200 and replay.json() == moved.json()

    # Same time, same claims, same booked-by; one revision; history and audit.
    after = conn.execute(
        "SELECT lower(during), upper(during), booked_by_contact_value, revision, "
        "subject_party_id FROM request_engine.reservations WHERE id = %s",
        (UUID(rid),),
    ).fetchone()
    assert after is not None
    assert after[:3] == before[:3] and after[3] == before[3] + 1 and after[4] == ana
    assert (
        conn.execute(
            "SELECT resource_id, during FROM request_engine.capacity_claims "
            "WHERE reservation_id = %s AND status = 'active' ORDER BY resource_id",
            (UUID(rid),),
        ).fetchall()
        == claims_before
    )
    assert conn.execute(
        "SELECT old_subject_party_id, new_subject_party_id, changed_by_principal_id, reason "
        "FROM request_engine.reservation_subject_changes WHERE reservation_id = %s",
        (UUID(rid),),
    ).fetchall() == [(pedro, ana, staff_id, "Pedro reservó para su esposa")]
    audit = conn.execute(
        "SELECT details FROM request_engine.audit_records "
        "WHERE command_name = 'booking.change_reservation_subject' AND aggregate_id = %s",
        (UUID(rid),),
    ).fetchall()
    assert len(audit) == 1
    assert audit[0][0]["old_subject_party_id"] == str(pedro)
    assert audit[0][0]["new_subject_party_id"] == str(ana)
    assert conn.execute(
        "SELECT count(*) FROM request_engine.outbox_messages "
        "WHERE event_type = 'reservation.subject_changed.v1' AND aggregate_id = %s",
        (UUID(rid),),
    ).fetchone() == (1,)
    # Pedro's «sí» is history, not Ana's answer.
    assert conn.execute(
        "SELECT attendance_status FROM request_read.reservation_status_v1 "
        "WHERE reservation_id = %s",
        (UUID(rid),),
    ).fetchone() == ("pending",)
    assert conn.execute(
        "SELECT count(*) FROM request_engine.attendance_responses WHERE reservation_id = %s",
        (UUID(rid),),
    ).fetchone() == (1,)

    # The worker's reconcile for reservation.subject_changed.v1: Pedro's pending
    # reminder is withdrawn and Ana gets her own.
    snapshot = await lifecycle.get_lifecycle_snapshot(org, UUID(rid))
    assert snapshot is not None and snapshot.subject_party_id == ana
    await intent.reconcile_reservation_notifications(snapshot, source_event_id=uuid4())
    # Pedro's planned reminder generation was stopped; Ana's fires for her.
    await fire_steps(conn, e2e_session_factory, org, rid, "appointment_reminder")
    reminders = conn.execute(
        "SELECT recipient_party_id, status FROM request_engine.communication_tasks "
        "WHERE source_id = %s AND purpose = 'appointment_reminder' ORDER BY created_at",
        (UUID(rid),),
    ).fetchall()
    assert reminders == [(pedro, "cancelled"), (ana, "pending")]

    # Authority follows the subject: Pedro's number no longer manages the appointment
    # (Ana holds her own number, so booked-by does not apply); Ana's does.
    async with client_with_actors(e2e_session_factory, actors) as client:
        current = conn.execute(
            "SELECT revision FROM request_engine.reservations WHERE id = %s", (UUID(rid),)
        ).fetchone()
        assert current is not None
        by_pedro = await client.post(
            f"/v1/appointments/{rid}/cancel",
            json={"expected_revision": current[0]},
            headers=_h("agent", PEDRO_PHONE),
        )
        assert by_pedro.status_code == 403, by_pedro.text
        by_ana = await client.post(
            f"/v1/appointments/{rid}/attendance",
            json={"response": "accepted", "expected_revision": current[0]},
            headers=_h("agent", ANA_PHONE),
        )
        assert by_ana.status_code == 200, by_ana.text
        assert by_ana.json()["response_status"] == "accepted"
        revision = by_ana.json()["reservation_revision"]
        # A cancelled appointment cannot change subject.
        cancelled = await client.post(
            f"/v1/appointments/{rid}/cancel",
            json={"expected_revision": revision},
            headers=_h("agent", ANA_PHONE),
        )
        assert cancelled.status_code == 200, cancelled.text
        late = await client.post(
            f"/v1/appointments/{rid}/change-subject",
            json={"subject_party_id": str(pedro), "expected_revision": revision + 1},
            headers=_h("staff"),
        )
        assert late.status_code == 409, late.text
        assert late.json()["error"]["details"]["reason"] == "not_confirmed"
