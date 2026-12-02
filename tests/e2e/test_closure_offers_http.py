"""Closed day: held alternatives, paced offers and the staff call list (T4) on PG 18.

Protected guarantee: INV-CLOSURE-OFFER-001 (owner decision 2026-11-10, design §4):
one offer per closure and appointment (never twice), nearest appointment first and
paced; 2-3 alternative times truly held (nobody else can book them) until the patient
answers or the holds expire; accepting moves the appointment into the held time with
the patient's own authority and gives the other held times back; no answer, a failed
notice or a stopped run puts the patient on the staff call list; a WhatsApp warning
stops the sending; only staff or the owner's bot (for the business Party) start it;
who triggered it and delivery are recorded; the generic «we closed» notice is not sent
to an appointment that gets the offer.

Plausible defects that must turn this red: a second start notifying again; holds that
do not block the time (or leak after accept/expiry/resolve); accept by a stranger's
number or into an expired hold; the other held times staying blocked; an unanswered or
undelivered patient never reaching the call list; sending continuing after a warning;
the patient assistant (an AGENT without the business Party) starting a mass notice;
the generic day_closed notice still written for an enrolled appointment.

Execution boundary: the real application over ASGI with the least-privilege runtime
role for HTTP; the worker steps (scheduled send/deadline handlers, the Outbox closure
handler, the delivery fact) through the same composition the worker uses. The closure
row and the passage of time are preconditions; outcomes are read from authoritative
rows (holds, claims, reservations, communication tasks).
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from request_engine.entrypoints.worker.closure_offer_events import (
    ClosureOfferComposition,
    ClosureOfferScheduledHandler,
)
from request_engine.entrypoints.worker.outbox_runtime import OutboxEvent
from request_engine.entrypoints.worker.patient_notice_events import PatientNoticeOutboxHandler
from request_engine.entrypoints.worker.reservation_lifecycle import PatientNoticeComposition
from request_engine.modules.booking.adapters.db.appointment_availability_reader import (
    PostgresAppointmentAvailabilityReader,
)
from request_engine.modules.booking.adapters.db.closure_offer_work import (
    PostgresClosureOfferWork,
)
from request_engine.modules.booking.adapters.db.notice_reader import (
    PostgresFollowUpRecallGuard,
    PostgresReservationNoticeReader,
)
from request_engine.modules.communications.adapters.db.closure_offer_intent import (
    PostgresClosureOfferNoticeIntent,
    PostgresQuietHoursNight,
)
from request_engine.modules.communications.adapters.db.patient_notice_intent import (
    PostgresPatientNoticeIntent,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.scheduling.postgres import ScheduledActionLease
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
        "appointments.reschedule",
        "appointments.subject_override",
        "appointments.closure_offers_start",
        "appointments.closure_offers_read",
        "appointments.closure_offers_manage",
    }
)
# The patient assistant: answers for the patient; even holding the start grant it
# cannot start a mass notice without the business Party it represents.
AGENT = frozenset(
    {
        "appointments.find_slots",
        "appointments.book",
        "appointments.read",
        "appointments.reschedule",
        "appointments.closure_offers_start",
        "channels.attest_inbound_contact",
    }
)
PHONES = ("+18095550711", "+18095550722", "+18095550733", "+18095550744")
STRANGER = "+18095550799"
CLOSED_DAY = datetime(2030, 1, 7, 4, 0, tzinfo=UTC)  # Monday 00:00 Santo Domingo


class _Warnings:
    def __init__(self) -> None:
        self.flag = False

    async def whatsapp_warning_since(self, organization_id: UUID, since: datetime) -> bool:
        return self.flag


def _h(token: str, contact: str | None = None, key: bool = True) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if contact is not None:
        headers["X-RE-Inbound-Contact"] = f"whatsapp:{contact}"
    if key:
        headers["Idempotency-Key"] = uuid4().hex
    return headers


def _lease(org: UUID, action: str, item_id: UUID) -> ScheduledActionLease:
    return cast(
        ScheduledActionLease,
        SimpleNamespace(
            organization_id=org,
            owner_module="booking",
            action_type=action,
            action_version=1,
            payload={"item_id": str(item_id)},
        ),
    )


@pytest.mark.asyncio
async def test_closed_day_offers_held_times_paced_with_call_list(  # noqa: C901, PLR0915
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    conn = e2e_admin_conn
    sandbox = seed_tenant_sandbox(conn, "closure-offers")
    org = sandbox.organization_id

    def one(sql: str, params: tuple[object, ...]) -> Any:
        row = conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
        assert row is not None
        return row[0]

    staff_id = cast(
        UUID,
        one(
            "INSERT INTO request_engine.principals (organization_id, principal_kind, "
            "external_subject) VALUES (%s, 'human', %s) RETURNING id",
            (org, f"staff-{uuid4().hex}"),
        ),
    )
    agent_id = cast(
        UUID,
        one(
            "INSERT INTO request_engine.principals (organization_id, principal_kind, "
            "external_subject) VALUES (%s, 'agent', %s) RETURNING id",
            (org, f"agent-{uuid4().hex}"),
        ),
    )
    patients: list[UUID] = []
    for index, phone in enumerate(PHONES):
        party = cast(
            UUID,
            one(
                "INSERT INTO request_engine.parties (organization_id, party_kind, "
                "display_name, source_kind) VALUES (%s, 'person', %s, 'operator') RETURNING id",
                (org, f"Paciente {index}"),
            ),
        )
        conn.execute(
            "INSERT INTO request_engine.party_contact_points (organization_id, party_id, "
            "channel, normalized_value, verified, source_kind, possession_verified_at, "
            "possession_method, possession_verified_by_principal_id, possession_provenance) "
            "VALUES (%s, %s, 'whatsapp', %s, true, 'operator', clock_timestamp(), "
            "'staff_attested', %s, 'cédula vista')",
            (org, party, phone, staff_id),
        )
        patients.append(party)

    def actor(caps: frozenset[str], kind: PrincipalKind, pid: UUID) -> ActorContext:
        return ActorContext(
            organization_id=org, principal_id=pid, capabilities=caps, principal_kind=kind
        )

    actors = {
        "staff": actor(STAFF, PrincipalKind.HUMAN, staff_id),
        "agent": actor(AGENT, PrincipalKind.AGENT, agent_id),
    }
    warnings = _Warnings()
    work = PostgresClosureOfferWork(
        e2e_session_factory,
        availability=PostgresAppointmentAvailabilityReader(e2e_session_factory),
        worker_principal_id=staff_id,
        warnings=warnings,
    )
    handler = ClosureOfferScheduledHandler(
        ClosureOfferComposition(
            work=work,
            reader=PostgresReservationNoticeReader(e2e_session_factory),
            notices=PostgresClosureOfferNoticeIntent(e2e_session_factory),
        )
    )

    async with client_with_actors(e2e_session_factory, actors) as client:

        async def slots(day: datetime) -> list[dict[str, Any]]:
            response = await client.get(
                "/v1/appointments/slots",
                params={
                    "offering_version_id": str(sandbox.offering_version_id),
                    "location_id": str(sandbox.location_id),
                    "window_start": day.isoformat(),
                    "window_end": (day + timedelta(days=1)).isoformat(),
                },
                headers=_h("staff", key=False),
            )
            assert response.status_code == 200, response.text
            return cast(list[dict[str, Any]], response.json())

        # Four patients booked on Monday 7 (09:00..10:30), each from their own number.
        monday = await slots(CLOSED_DAY)
        reservations: list[dict[str, Any]] = []
        for index, party in enumerate(patients):
            booked = await client.post(
                "/v1/appointments",
                json={"option_id": monday[index]["option_id"], "subject_party_id": str(party)},
                headers=_h("agent", PHONES[index]),
            )
            assert booked.status_code == 201, booked.text
            reservations.append(booked.json())
        # The doctor will not be there: the whole Monday closes (precondition).
        closure_id = cast(
            UUID,
            one(
                "INSERT INTO request_engine.location_hours_exceptions (organization_id, "
                "location_id, during, exception_kind, active) VALUES (%s, %s, "
                "tstzrange(%s, %s, '[)'), 'unavailable', true) RETURNING id",
                (org, sandbox.location_id, CLOSED_DAY, CLOSED_DAY + timedelta(days=1)),
            ),
        )
        start_body = {
            "closure_kind": "location_closed",
            "closure_id": str(closure_id),
            "patient_reason": "doctor_unavailable",
        }
        # The patient assistant never starts a mass notice.
        refused = await client.post(
            "/v1/appointments/closure-offers", json=start_body, headers=_h("agent")
        )
        assert refused.status_code == 403, refused.text
        assert refused.json()["error"]["code"] == "human_staff_required"

        started = await client.post(
            "/v1/appointments/closure-offers", json=start_body, headers=_h("staff")
        )
        assert started.status_code == 201, started.text
        run = started.json()
        assert run["counts"]["total"] == 4 and run["counts"]["queued"] == 4
        assert run["triggered_by_principal_id"] == str(staff_id)
        # A second start (another click, the bot retrying) is the same run: never twice.
        again = await client.post(
            "/v1/appointments/closure-offers", json=start_body, headers=_h("staff")
        )
        assert again.status_code == 200 and again.json()["id"] == run["id"]
        assert conn.execute(
            "SELECT count(*) FROM request_engine.closure_offer_items WHERE run_id = %s",
            (UUID(run["id"]),),
        ).fetchone() == (4,)
        items = conn.execute(
            "SELECT id, reservation_id, send_at FROM request_engine.closure_offer_items "
            "WHERE run_id = %s ORDER BY ordinal",
            (UUID(run["id"]),),
        ).fetchall()
        # Nearest first, paced 60-120 s apart, each with its own scheduled send.
        assert [str(row[1]) for row in items] == [r["id"] for r in reservations]
        gaps = [(b[2] - a[2]).total_seconds() for a, b in zip(items, items[1:], strict=False)]
        assert all(60 <= gap <= 120 for gap in gaps), gaps
        assert conn.execute(
            "SELECT count(*) FROM request_engine.scheduled_actions WHERE organization_id = %s "
            "AND owner_module = 'booking' AND action_type = 'closure_offer.send'",
            (org,),
        ).fetchone() == (4,)

        # The closure's Outbox fact arrives: enrolled appointments get no generic notice.
        await PatientNoticeOutboxHandler(
            PatientNoticeComposition(
                reader=PostgresReservationNoticeReader(e2e_session_factory),
                notices=PostgresPatientNoticeIntent(
                    e2e_session_factory, follow_up_guard=PostgresFollowUpRecallGuard()
                ),
            ),
            closure_offers=work,
        ).handle_closure(
            OutboxEvent(
                id=uuid4(),
                organization_id=org,
                event_type="catalog.location_closed.v1",
                schema_version=1,
                aggregate_kind="LocationHoursException",
                aggregate_id=closure_id,
                payload={
                    "location_id": str(sandbox.location_id),
                    "exception_id": str(closure_id),
                    "start_at": CLOSED_DAY.isoformat(),
                    "end_at": (CLOSED_DAY + timedelta(days=1)).isoformat(),
                },
            )
        )
        assert conn.execute(
            "SELECT count(*) FROM request_engine.communication_tasks WHERE organization_id = %s "
            "AND template_key = 'reservation_changed.day_closed'",
            (org,),
        ).fetchone() == (0,)

        # Send steps for patients 0, 1 and 2: three held times each, a notice each.
        for item_id, _, _ in items[:3]:
            await handler.handle(_lease(org, "closure_offer.send", item_id))
            await handler.handle(_lease(org, "closure_offer.send", item_id))  # retry: no-op
        held = conn.execute(
            "SELECT i.reservation_id, s.ordinal, s.start_at, h.status, h.expires_at "
            "FROM request_engine.closure_offer_slots s "
            "JOIN request_engine.closure_offer_items i ON i.id = s.item_id "
            "JOIN request_engine.capacity_holds h ON h.id = s.hold_id "
            "WHERE i.run_id = %s ORDER BY i.ordinal, s.ordinal",
            (UUID(run["id"]),),
        ).fetchall()
        assert len(held) == 9 and {row[3] for row in held} == {"active"}
        held_starts = [row[2] for row in held]
        assert len(set(held_starts)) == 9  # nobody holds the same time twice
        assert all(start >= CLOSED_DAY + timedelta(days=1) for start in held_starts)
        tasks = conn.execute(
            "SELECT source_id, render_context FROM request_engine.communication_tasks "
            "WHERE organization_id = %s AND template_key = 'reservation_changed.closure_offer'",
            (org,),
        ).fetchall()
        assert len(tasks) == 3
        first_context = next(c for s, c in tasks if str(s) == reservations[0]["id"])
        assert [a["slot"] for a in first_context["alternatives"]] == [1, 2, 3]
        assert first_context["patient_reason"] == "doctor_unavailable"
        # A held time is not offered to anybody else.
        next_monday = await slots(CLOSED_DAY + timedelta(days=7))
        open_starts = {datetime.fromisoformat(s["start_at"]) for s in next_monday}
        assert not open_starts & set(held_starts)

        # A WhatsApp warning arrives before patient 3: sending stops, she goes to the
        # call list, nothing is held for her.
        warnings.flag = True
        await handler.handle(_lease(org, "closure_offer.send", items[3][0]))
        assert conn.execute(
            "SELECT status, call_reason FROM request_engine.closure_offer_items WHERE id = %s",
            (items[3][0],),
        ).fetchone() == ("call_list", "sending_stopped")
        assert conn.execute(
            "SELECT status, stop_reason FROM request_engine.closure_offer_runs WHERE id = %s",
            (UUID(run["id"]),),
        ).fetchone() == ("stopped", "whatsapp_warning")

        # Patient 0 answers «el segundo» from her own number; a stranger cannot.
        rid0 = reservations[0]["id"]
        offer = await client.get(
            f"/v1/appointments/{rid0}/closure-offer", headers=_h("agent", PHONES[0], key=False)
        )
        assert offer.status_code == 200, offer.text
        assert [s["slot"] for s in offer.json()["slots"]] == [1, 2, 3]
        stranger = await client.get(
            f"/v1/appointments/{rid0}/closure-offer", headers=_h("agent", STRANGER, key=False)
        )
        assert stranger.status_code == 403, stranger.text
        accept_body = {"slot": 2, "expected_revision": reservations[0]["revision"]}
        by_stranger = await client.post(
            f"/v1/appointments/{rid0}/closure-offer/accept",
            json=accept_body,
            headers=_h("agent", STRANGER),
        )
        assert by_stranger.status_code == 403, by_stranger.text
        accepted = await client.post(
            f"/v1/appointments/{rid0}/closure-offer/accept",
            json=accept_body,
            headers=_h("agent", PHONES[0]),
        )
        assert accepted.status_code == 200, accepted.text
        assert datetime.fromisoformat(accepted.json()["start_at"]) == held[1][2]
        # The other two held times are free again; the taken one is the appointment's.
        assert conn.execute(
            "SELECT s.ordinal, s.status, h.status FROM request_engine.closure_offer_slots s "
            "JOIN request_engine.capacity_holds h ON h.id = s.hold_id "
            "JOIN request_engine.closure_offer_items i ON i.id = s.item_id "
            "WHERE i.reservation_id = %s ORDER BY s.ordinal",
            (UUID(rid0),),
        ).fetchall() == [
            (1, "released", "released"),
            (2, "taken", "released"),
            (3, "released", "released"),
        ]
        assert conn.execute(
            "SELECT count(*) FROM request_engine.capacity_claims c "
            "JOIN request_engine.closure_offer_slots s ON s.hold_id = c.hold_id "
            "JOIN request_engine.closure_offer_items i ON i.id = s.item_id "
            "WHERE i.reservation_id = %s AND c.status = 'active'",
            (UUID(rid0),),
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT lower(during) FROM request_engine.reservations WHERE id = %s", (UUID(rid0),)
        ).fetchone() == (held[1][2],)
        again_accept = await client.post(
            f"/v1/appointments/{rid0}/closure-offer/accept",
            json={"slot": 1, "expected_revision": accepted.json()["revision"]},
            headers=_h("agent", PHONES[0]),
        )
        assert again_accept.status_code == 404, again_accept.text

        # Patient 1: «ninguna me sirve» -> holds released, item declined.
        rid1 = reservations[1]["id"]
        declined = await client.post(
            f"/v1/appointments/{rid1}/closure-offer/decline",
            json={"expected_revision": reservations[1]["revision"]},
            headers=_h("agent", PHONES[1]),
        )
        assert declined.status_code == 200, declined.text
        assert conn.execute(
            "SELECT DISTINCT h.status FROM request_engine.closure_offer_slots s "
            "JOIN request_engine.capacity_holds h ON h.id = s.hold_id "
            "JOIN request_engine.closure_offer_items i ON i.id = s.item_id "
            "WHERE i.reservation_id = %s",
            (UUID(rid1),),
        ).fetchall() == [("released",)]

        # Patient 2 never answers: the delivery fact is recorded, then the answer window
        # and the holds run out -> call list, holds expired.
        item2 = items[2][0]
        task2 = cast(
            UUID,
            one(
                "SELECT notice_task_id FROM request_engine.closure_offer_items WHERE id = %s",
                (item2,),
            ),
        )
        await work.record_delivery(org, task2, delivered=True)
        await handler.handle(_lease(org, "closure_offer.answer_due", item2))
        await handler.handle(_lease(org, "closure_offer.holds_expire", item2))
        assert conn.execute(
            "SELECT status, call_reason, delivered_at IS NOT NULL "
            "FROM request_engine.closure_offer_items WHERE id = %s",
            (item2,),
        ).fetchone() == ("call_list", "no_answer", True)
        assert conn.execute(
            "SELECT DISTINCT h.status FROM request_engine.closure_offer_slots s "
            "JOIN request_engine.capacity_holds h ON h.id = s.hold_id WHERE s.item_id = %s",
            (item2,),
        ).fetchall() == [("expired",)]

        # Staff progress and call list.
        detail = await client.get(
            f"/v1/appointments/closure-offers/{run['id']}", headers=_h("staff", key=False)
        )
        assert detail.status_code == 200, detail.text
        counts = detail.json()["run"]["counts"]
        assert (counts["moved"], counts["declined"], counts["call_list"]) == (1, 1, 2)
        assert (counts["sent"], counts["delivered"], counts["answered"]) == (3, 1, 2)
        call_list = [i for i in detail.json()["items"] if i["status"] == "call_list"]
        assert {i["contact_value"] for i in call_list} == {PHONES[2], PHONES[3]}
        # Staff called patient 2 and recorded it (HUMAN only, revision-checked).
        to_resolve = next(i for i in call_list if i["id"] == str(item2))
        by_agent = await client.post(
            f"/v1/appointments/closure-offers/items/{item2}/resolve",
            json={"expected_revision": to_resolve["revision"], "resolution": "unreachable"},
            headers=_h("agent"),
        )
        assert by_agent.status_code == 403, by_agent.text
        resolved = await client.post(
            f"/v1/appointments/closure-offers/items/{item2}/resolve",
            json={
                "expected_revision": to_resolve["revision"],
                "resolution": "rescheduled",
                "note": "La llamamos y pasó al lunes 14",
            },
            headers=_h("staff"),
        )
        assert resolved.status_code == 200, resolved.text
        assert resolved.json()["status"] == "resolved"
        assert resolved.json()["resolution"] == "rescheduled"

    # Who triggered it is audited.
    assert conn.execute(
        "SELECT actor_principal_id FROM request_engine.audit_records "
        "WHERE command_name = 'booking.start_closure_offers' AND aggregate_id = %s",
        (UUID(run["id"]),),
    ).fetchall() == [(staff_id,)]


@pytest.mark.asyncio
async def test_held_times_last_through_waking_hours_and_belong_to_their_patient(  # noqa: PLR0915
    e2e_admin_conn: PgConnection, e2e_session_factory: SessionFactory
) -> None:
    """Simulated week 2026-11 (INV-CLOSURE-OFFER-001).

    * An offer sent at 6:40 p. m. held its times «hasta las 6:40 a. m.»: the deadline is
      now read on the Location's clock against the organization's quiet hours and moved
      to a usable hour. Oracle independent of the clock the suite runs at: with a quiet
      window of 12:00-11:00 every instant is night or first morning hours, so the
      deadline is always exactly 5:00 p. m. in Santo Domingo.
    * A patient asked, through the ordinary reschedule, for a time held for her and was
      refused; she took another time and her three holds kept blocking the others. The
      ordinary reschedule now gives her own held times back first.

    Plausible defects: the flat 12 hours (or the default 21:00-07:00 night) used instead
    of the organization's window; the window read in UTC; a patient blocked by her own
    hold; another patient able to take a time held for somebody else; holds released by
    a refused reschedule (no rollback); holds left active after the appointment moved by
    the ordinary path.
    """

    conn = e2e_admin_conn
    sandbox = seed_tenant_sandbox(conn, "closure-own-holds")
    org = sandbox.organization_id
    conn.execute(
        "INSERT INTO request_engine.organization_quiet_hours (organization_id, enabled, "
        "local_start, local_end, timezone, revision) VALUES (%s, true, '12:00', '11:00', "
        "NULL, 1)",
        (org,),
    )

    def one(sql: str, params: tuple[object, ...]) -> Any:
        row = conn.execute(sql, params).fetchone()  # type: ignore[arg-type]
        assert row is not None
        return row[0]

    staff_id = cast(
        UUID,
        one(
            "INSERT INTO request_engine.principals (organization_id, principal_kind, "
            "external_subject) VALUES (%s, 'human', %s) RETURNING id",
            (org, f"staff-{uuid4().hex}"),
        ),
    )
    agent_id = cast(
        UUID,
        one(
            "INSERT INTO request_engine.principals (organization_id, principal_kind, "
            "external_subject) VALUES (%s, 'agent', %s) RETURNING id",
            (org, f"agent-{uuid4().hex}"),
        ),
    )
    patients: list[UUID] = []
    for index, phone in enumerate(PHONES[:2]):
        party = cast(
            UUID,
            one(
                "INSERT INTO request_engine.parties (organization_id, party_kind, "
                "display_name, source_kind) VALUES (%s, 'person', %s, 'operator') RETURNING id",
                (org, f"Paciente {index}"),
            ),
        )
        conn.execute(
            "INSERT INTO request_engine.party_contact_points (organization_id, party_id, "
            "channel, normalized_value, verified, source_kind, possession_verified_at, "
            "possession_method, possession_verified_by_principal_id, possession_provenance) "
            "VALUES (%s, %s, 'whatsapp', %s, true, 'operator', clock_timestamp(), "
            "'staff_attested', %s, 'cédula vista')",
            (org, party, phone, staff_id),
        )
        patients.append(party)
    actors = {
        "staff": ActorContext(
            organization_id=org,
            principal_id=staff_id,
            capabilities=STAFF,
            principal_kind=PrincipalKind.HUMAN,
        ),
        "agent": ActorContext(
            organization_id=org,
            principal_id=agent_id,
            capabilities=AGENT,
            principal_kind=PrincipalKind.AGENT,
        ),
    }
    handler = ClosureOfferScheduledHandler(
        ClosureOfferComposition(
            work=PostgresClosureOfferWork(
                e2e_session_factory,
                availability=PostgresAppointmentAvailabilityReader(e2e_session_factory),
                worker_principal_id=staff_id,
                night=PostgresQuietHoursNight(e2e_session_factory),
            ),
            reader=PostgresReservationNoticeReader(e2e_session_factory),
            notices=PostgresClosureOfferNoticeIntent(e2e_session_factory),
        )
    )

    def slot_rows(reservation_id: str) -> list[tuple[int, str, str, datetime]]:
        return cast(
            list[tuple[int, str, str, datetime]],
            conn.execute(
                "SELECT s.ordinal, s.status, h.status, s.start_at "
                "FROM request_engine.closure_offer_slots s "
                "JOIN request_engine.capacity_holds h ON h.id = s.hold_id "
                "JOIN request_engine.closure_offer_items i ON i.id = s.item_id "
                "WHERE i.reservation_id = %s ORDER BY s.ordinal",
                (UUID(reservation_id),),
            ).fetchall(),
        )

    def live_hold_claims(reservation_id: str) -> int:
        return cast(
            int,
            one(
                "SELECT count(*) FROM request_engine.capacity_claims c "
                "JOIN request_engine.closure_offer_slots s ON s.hold_id = c.hold_id "
                "JOIN request_engine.closure_offer_items i ON i.id = s.item_id "
                "WHERE i.reservation_id = %s AND c.status = 'active'",
                (UUID(reservation_id),),
            ),
        )

    async with client_with_actors(e2e_session_factory, actors) as client:

        async def slots(day: datetime, days: int = 1) -> list[dict[str, Any]]:
            response = await client.get(
                "/v1/appointments/slots",
                params={
                    "offering_version_id": str(sandbox.offering_version_id),
                    "location_id": str(sandbox.location_id),
                    "window_start": day.isoformat(),
                    "window_end": (day + timedelta(days=days)).isoformat(),
                    "limit": 200,
                },
                headers=_h("staff", key=False),
            )
            assert response.status_code == 200, response.text
            return cast(list[dict[str, Any]], response.json())

        monday = await slots(CLOSED_DAY)
        reservations: list[dict[str, Any]] = []
        for index, party in enumerate(patients):
            booked = await client.post(
                "/v1/appointments",
                json={"option_id": monday[index]["option_id"], "subject_party_id": str(party)},
                headers=_h("agent", PHONES[index]),
            )
            assert booked.status_code == 201, booked.text
            reservations.append(booked.json())
        closure_id = cast(
            UUID,
            one(
                "INSERT INTO request_engine.location_hours_exceptions (organization_id, "
                "location_id, during, exception_kind, active) VALUES (%s, %s, "
                "tstzrange(%s, %s, '[)'), 'unavailable', true) RETURNING id",
                (org, sandbox.location_id, CLOSED_DAY, CLOSED_DAY + timedelta(days=1)),
            ),
        )
        started = await client.post(
            "/v1/appointments/closure-offers",
            json={"closure_kind": "location_closed", "closure_id": str(closure_id)},
            headers=_h("staff"),
        )
        assert started.status_code == 201, started.text
        items = conn.execute(
            "SELECT id FROM request_engine.closure_offer_items WHERE run_id = %s ORDER BY ordinal",
            (UUID(started.json()["id"]),),
        ).fetchall()
        # What anybody could book before anything is held (the options stay valid); the
        # sandbox opens on Mondays, so the alternatives are the next two.
        options = {
            datetime.fromisoformat(slot["start_at"]): slot
            for slot in await slots(CLOSED_DAY + timedelta(days=1), days=14)
        }
        for (item_id,) in items:
            await handler.handle(_lease(org, "closure_offer.send", item_id))

        rid0, rid1 = reservations[0]["id"], reservations[1]["id"]
        held0, held1 = slot_rows(rid0), slot_rows(rid1)
        assert [row[1:3] for row in held0 + held1] == [("held", "active")] * 6
        assert not {row[3] for row in held0} & {row[3] for row in held1}

        # The deadline: 5:00 p. m. in Santo Domingo (21:00 UTC), at least 12 h away, on
        # the item, on every hold and in the words of the notice.
        deadlines = conn.execute(
            "SELECT i.offered_at, i.holds_expire_at, h.expires_at "
            "FROM request_engine.closure_offer_items i "
            "JOIN request_engine.closure_offer_slots s ON s.item_id = i.id "
            "JOIN request_engine.capacity_holds h ON h.id = s.hold_id "
            "WHERE i.organization_id = %s",
            (org,),
        ).fetchall()
        assert len(deadlines) == 6
        for offered_at, item_deadline, hold_deadline_at in deadlines:
            assert item_deadline == hold_deadline_at
            assert item_deadline.astimezone(UTC).time() == datetime(2030, 1, 1, 21, 0).time()
            assert timedelta(hours=12) <= item_deadline - offered_at < timedelta(hours=42)
        told = conn.execute(
            "SELECT render_context->>'holds_expire_at', expires_at "
            "FROM request_engine.communication_tasks WHERE organization_id = %s "
            "AND template_key = 'reservation_changed.closure_offer'",
            (org,),
        ).fetchall()
        assert len(told) == 2
        assert {datetime.fromisoformat(text) for text, _ in told} == {row[1] for row in deadlines}

        # Patient 1 cannot take a time held for patient 0 through the ordinary
        # reschedule, and the refusal leaves her own offer exactly as it was.
        foreign = await client.post(
            f"/v1/appointments/{rid1}/reschedule",
            json={
                "option_id": options[held0[1][3]]["option_id"],
                "expected_revision": reservations[1]["revision"],
            },
            headers=_h("agent", PHONES[1]),
        )
        assert foreign.status_code == 409, foreign.text
        assert slot_rows(rid1) == held1
        assert (
            one(
                "SELECT status FROM request_engine.closure_offer_items WHERE reservation_id = %s",
                (UUID(rid1),),
            )
            == "offered"
        )

        # Patient 0 asks for the first time held for her through the ordinary reschedule.
        own = await client.post(
            f"/v1/appointments/{rid0}/reschedule",
            json={
                "option_id": options[held0[0][3]]["option_id"],
                "expected_revision": reservations[0]["revision"],
            },
            headers=_h("agent", PHONES[0]),
        )
        assert own.status_code == 200, own.text
        assert datetime.fromisoformat(own.json()["start_at"]) == held0[0][3]
        assert [row[:3] for row in slot_rows(rid0)] == [
            (1, "taken", "released"),
            (2, "released", "released"),
            (3, "released", "released"),
        ]
        assert live_hold_claims(rid0) == 0
        assert conn.execute(
            "SELECT status, moved_to_start_at FROM request_engine.closure_offer_items "
            "WHERE reservation_id = %s",
            (UUID(rid0),),
        ).fetchone() == ("moved", held0[0][3])
        assert conn.execute(
            "SELECT lower(during), status FROM request_engine.reservations WHERE id = %s",
            (UUID(rid0),),
        ).fetchone() == (held0[0][3], "confirmed")

        # Patient 1 takes a time that was never held: her three holds are free again.
        taken = {row[3] for row in held0 + held1}
        free_start = next(start for start in sorted(options) if start not in taken)
        elsewhere = await client.post(
            f"/v1/appointments/{rid1}/reschedule",
            json={
                "option_id": options[free_start]["option_id"],
                "expected_revision": reservations[1]["revision"],
            },
            headers=_h("agent", PHONES[1]),
        )
        assert elsewhere.status_code == 200, elsewhere.text
        assert [row[:3] for row in slot_rows(rid1)] == [
            (1, "released", "released"),
            (2, "released", "released"),
            (3, "released", "released"),
        ]
        assert live_hold_claims(rid1) == 0
        assert conn.execute(
            "SELECT status, moved_to_start_at FROM request_engine.closure_offer_items "
            "WHERE reservation_id = %s",
            (UUID(rid1),),
        ).fetchone() == ("moved", free_start)
        # Open to everybody again: her held times and the two patient 0 did not take.
        open_now = {
            datetime.fromisoformat(slot["start_at"])
            for slot in await slots(CLOSED_DAY + timedelta(days=1), days=14)
        }
        assert {row[3] for row in held1} | {held0[1][3], held0[2][3]} <= open_now
        assert not {held0[0][3], free_start} & open_now
