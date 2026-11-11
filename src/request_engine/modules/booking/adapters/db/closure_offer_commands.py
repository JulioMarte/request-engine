"""Closure offers (T4): start, answer (accept / decline), staff resolve and stop.

Lock orders:

* start: run row (unique closure key) only; Reservations are read, not locked (the paced
  send step locks each one when it holds alternatives);
* answer: Reservation FOR UPDATE -> subject authority -> item FOR UPDATE -> slot ->
  hold -> Resources (the reschedule order plus the hold);
* resolve / stop: item (or run) FOR UPDATE -> holds -> Resources.
"""

import json
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.adapters.db.closure_offer_reader import (
    read_item,
    read_run_in,
)
from request_engine.modules.booking.adapters.db.closure_offer_work import (
    paced_offset,
    release_item_slots,
    reschedule_command_from_option,
    stop_run,
)
from request_engine.modules.booking.adapters.db.commitment_commands import (
    apply_reschedule,
    lock_reservation_row,
    validate_reschedule_target,
)
from request_engine.modules.booking.adapters.db.reservation_commands import (
    ensure_reservation_revision,
    reservation_from_json,
    reservation_to_json,
)
from request_engine.modules.booking.adapters.db.served_visit_guard import (
    ensure_reservation_not_served,
)
from request_engine.modules.booking.adapters.db.slot_offer_capacity import (
    PostgresSlotOfferCapacity,
)
from request_engine.modules.booking.adapters.db.subject_authority import require_subject_authority
from request_engine.modules.booking.application.authority import MANAGE_APPOINTMENT_SCOPE
from request_engine.modules.booking.application.closure_offers import (
    AnswerClosureOfferCommand,
    ClosureOfferItem,
    ClosureOfferRun,
    ResolveClosureOfferCommand,
    StartClosureOffersCommand,
    StopClosureOffersCommand,
)
from request_engine.modules.booking.application.errors import (
    AppointmentOptionStale,
    AppointmentUnavailable,
    ClosureNotFound,
    ClosureOfferNotFound,
    ClosureOfferRevisionConflict,
    ClosureOfferRunNotFound,
    ClosureOfferSlotUnavailable,
    ReservationNotReschedulable,
)
from request_engine.modules.booking.contracts.appointments import Reservation
from request_engine.modules.booking.contracts.closure_offers import (
    CLOSURE_OFFER_ACTION_VERSION,
    CLOSURE_OFFER_SEND_ACTION,
)
from request_engine.modules.booking.contracts.slot_offer_capacity import ReleaseSlotOfferHold
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.outbox.postgres import append_outbox
from request_engine.platform.scheduling.store import schedule_action
from request_engine.platform.security.operational_authority import (
    MANAGE_CONTEXTUAL_SUPPLY_SCOPE,
    MANAGE_OPERATIONAL_PROFILE_SCOPE,
    require_operational_authority,
)

_OPEN = ("offered", "call_list")


class PostgresClosureOfferCommands:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def start(self, command: StartClosureOffersCommand) -> tuple[ClosureOfferRun, bool]:
        org = command.organization_id
        fingerprint = command_fingerprint(
            "booking.start_closure_offers",
            {
                "closure_kind": command.closure_kind,
                "closure_id": command.closure_id,
                "authority_party_id": command.authority_party_id,
                "hold_hours": command.hold_hours,
                "answer_minutes": command.answer_minutes,
                "patient_reason": command.patient_reason,
            },
        )
        async with tenant_transaction(self._session_factory, org) as session:
            authority: dict[str, object] = {"mode": "operator"}
            if command.is_agent:
                if command.authority_party_id is None:
                    raise ValueError("authority_party_id is required for an agent")
                grant = await require_operational_authority(
                    session,
                    organization_id=org,
                    principal_id=command.principal_id,
                    authority_party_id=command.authority_party_id,
                    # Whoever may close it may offer: the Location profile scope for a closed
                    # day, the supply scope for a provider block.
                    scope_key=(
                        MANAGE_OPERATIONAL_PROFILE_SCOPE
                        if command.closure_kind == "location_closed"
                        else MANAGE_CONTEXTUAL_SUPPLY_SCOPE
                    ),
                )
                authority = {"mode": "representation", **grant.audit_details()}
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=command.principal_id,
                capability="booking.start_closure_offers",
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                run = await read_run_in(session, org, UUID(cast(str, replay["run_id"])))
                return run, False
            existing = (
                await session.execute(
                    text(
                        "SELECT id FROM request_engine.closure_offer_runs WHERE "
                        "organization_id = :org AND closure_kind = :kind AND closure_id = :id"
                    ),
                    {"org": org, "kind": command.closure_kind, "id": command.closure_id},
                )
            ).scalar_one_or_none()
            if existing is not None:
                # One run per closure: a second start is the same run (never twice).
                await complete_idempotency(session, idempotency_id, {"run_id": str(existing)})
                return await read_run_in(session, org, cast(UUID, existing)), False
            closure = await _read_closure(session, org, command)
            run_id = cast(
                UUID,
                (
                    await session.execute(
                        text(
                            """
                            INSERT INTO request_engine.closure_offer_runs (
                                organization_id, closure_kind, closure_id, location_id,
                                resource_id, closure_start_at, closure_end_at, patient_reason,
                                hold_hours, answer_minutes, triggered_by_principal_id
                            ) VALUES (:org, :kind, :closure, :location, :resource, :start_at,
                                      :end_at, :reason, :hold, :answer, :principal)
                            ON CONFLICT (organization_id, closure_kind, closure_id) DO NOTHING
                            RETURNING id
                            """
                        ),
                        {
                            "org": org,
                            "kind": command.closure_kind,
                            "closure": command.closure_id,
                            "location": closure["location_id"],
                            "resource": closure["resource_id"],
                            "start_at": closure["start_at"],
                            "end_at": closure["end_at"],
                            "reason": command.patient_reason,
                            "hold": command.hold_hours,
                            "answer": command.answer_minutes,
                            "principal": command.principal_id,
                        },
                    )
                ).scalar_one(),
            )
            count = await _enqueue_items(session, org, run_id, closure)
            await append_audit(
                session,
                organization_id=org,
                principal_id=command.principal_id,
                command_name="booking.start_closure_offers",
                aggregate_kind="ClosureOfferRun",
                aggregate_id=run_id,
                idempotency_id=idempotency_id,
                details={
                    "closure_kind": command.closure_kind,
                    "closure_id": str(command.closure_id),
                    "affected": count,
                    "hold_hours": command.hold_hours,
                    "answer_minutes": command.answer_minutes,
                    "authority": authority,
                },
            )
            await append_outbox(
                session,
                organization_id=org,
                event_type="appointments.closure_offers_started.v1",
                aggregate_kind="ClosureOfferRun",
                aggregate_id=run_id,
                payload={
                    "run_id": str(run_id),
                    "closure_kind": command.closure_kind,
                    "closure_id": str(command.closure_id),
                    "affected": count,
                },
            )
            await complete_idempotency(session, idempotency_id, {"run_id": str(run_id)})
            return await read_run_in(session, org, run_id), True

    async def answer(self, command: AnswerClosureOfferCommand) -> Reservation | None:
        org = command.organization_id
        capability = (
            "booking.decline_closure_offer"
            if command.slot is None
            else "booking.accept_closure_offer"
        )
        fingerprint = command_fingerprint(
            capability,
            {
                "reservation_id": command.reservation_id,
                "expected_revision": command.expected_revision,
                "slot": command.slot,
            },
        )
        async with tenant_transaction(self._session_factory, org) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=command.principal_id,
                capability=capability,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                raw = replay.get("reservation")
                return reservation_from_json(cast(dict[str, object], raw)) if raw else None
            row = await lock_reservation_row(session, org, command.reservation_id)
            authority = await require_subject_authority(
                session,
                organization_id=org,
                principal_id=command.principal_id,
                subject_party_id=cast(UUID, row["subject_party_id"]),
                scope_key=MANAGE_APPOINTMENT_SCOPE,
                allow_operator_override=command.allow_subject_override,
                inbound_contact=command.inbound_contact,
                reservation_id=command.reservation_id,
            )
            ensure_reservation_revision(row, command.reservation_id, command.expected_revision)
            status = cast(str, row["status"])
            if status != "confirmed":
                raise ReservationNotReschedulable(command.reservation_id, status)
            item = (
                (
                    await session.execute(
                        text(
                            "SELECT id FROM request_engine.closure_offer_items "
                            "WHERE organization_id = :org AND reservation_id = :rid "
                            "AND status = ANY(CAST(:open AS text[])) "
                            "ORDER BY created_at DESC LIMIT 1 FOR UPDATE"
                        ),
                        {"org": org, "rid": command.reservation_id, "open": list(_OPEN)},
                    )
                )
                .mappings()
                .first()
            )
            if item is None:
                raise ClosureOfferNotFound(command.reservation_id)
            item_id = cast(UUID, item["id"])
            if command.slot is None:
                await release_item_slots(session, org, item_id, terminal="released")
                await _set_item(session, org, item_id, "declined")
                await append_audit(
                    session,
                    organization_id=org,
                    principal_id=command.principal_id,
                    command_name="booking.decline_closure_offer",
                    aggregate_kind="ClosureOfferItem",
                    aggregate_id=item_id,
                    idempotency_id=idempotency_id,
                    details={
                        "reservation_id": str(command.reservation_id),
                        "subject_authority": authority.audit_details(),
                    },
                )
                await complete_idempotency(session, idempotency_id, {"reservation": None})
                return None
            await ensure_reservation_not_served(session, org, command.reservation_id)
            slot = (
                (
                    await session.execute(
                        text(
                            "SELECT s.id, s.hold_id, s.option, s.status, "
                            "(h.status = 'active' AND h.expires_at > clock_timestamp()) AS live "
                            "FROM request_engine.closure_offer_slots s "
                            "JOIN request_engine.capacity_holds h ON h.organization_id = "
                            "s.organization_id AND h.id = s.hold_id "
                            "WHERE s.organization_id = :org AND s.item_id = :item "
                            "AND s.ordinal = :ordinal FOR UPDATE OF s, h"
                        ),
                        {"org": org, "item": item_id, "ordinal": command.slot},
                    )
                )
                .mappings()
                .first()
            )
            if slot is None or slot["status"] != "held" or not slot["live"]:
                raise ClosureOfferSlotUnavailable(command.reservation_id, command.slot)
            # The hold gives its time back inside this transaction; the same revalidation
            # as reschedule then moves the Reservation into it (a stale option rolls the
            # whole answer back and the hold stays).
            await PostgresSlotOfferCapacity().release_slot_offer_hold(
                session,
                ReleaseSlotOfferHold(
                    organization_id=org,
                    hold_id=cast(UUID, slot["hold_id"]),
                    terminal_status="released",
                ),
            )
            option = cast(dict[str, object], slot["option"])
            if isinstance(option, str):
                option = cast(dict[str, object], json.loads(option))
            reschedule = reschedule_command_from_option(
                option,
                organization_id=org,
                principal_id=command.principal_id,
                reservation_id=command.reservation_id,
                idempotency_key=command.idempotency_key,
                expected_revision=command.expected_revision,
                allow_subject_override=command.allow_subject_override,
                inbound_contact=command.inbound_contact,
            )
            try:
                target = await validate_reschedule_target(session, reschedule, row)
            except (AppointmentOptionStale, AppointmentUnavailable):
                raise ClosureOfferSlotUnavailable(command.reservation_id, command.slot) from None
            reservation = await apply_reschedule(
                session,
                reschedule,
                reservation_row=row,
                authority_details=authority.audit_details(),
                initiated_by=authority.initiated_by(),
                target=target,
                idempotency_id=idempotency_id,
                audit_extra={
                    "closure_offer_item_id": str(item_id),
                    "closure_offer_slot": command.slot,
                },
            )
            await session.execute(
                text(
                    "UPDATE request_engine.closure_offer_slots SET status = 'taken', "
                    "updated_at = clock_timestamp() WHERE organization_id = :org AND id = :id"
                ),
                {"org": org, "id": slot["id"]},
            )
            await release_item_slots(session, org, item_id, terminal="released")
            await _set_item(session, org, item_id, "moved", moved_to=target.start_at)
            await complete_idempotency(
                session, idempotency_id, {"reservation": reservation_to_json(reservation)}
            )
            return reservation

    async def resolve(self, command: ResolveClosureOfferCommand) -> ClosureOfferItem:
        org = command.organization_id
        fingerprint = command_fingerprint(
            "booking.resolve_closure_offer",
            {
                "item_id": command.item_id,
                "expected_revision": command.expected_revision,
                "resolution": command.resolution,
                "note": command.note,
            },
        )
        async with tenant_transaction(self._session_factory, org) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=command.principal_id,
                capability="booking.resolve_closure_offer",
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return await read_item(session, org, command.item_id)
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT status, revision FROM request_engine.closure_offer_items "
                            "WHERE organization_id = :org AND id = :item FOR UPDATE"
                        ),
                        {"org": org, "item": command.item_id},
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise ClosureOfferNotFound(command.item_id)
            if cast(int, row["revision"]) != command.expected_revision:
                raise ClosureOfferRevisionConflict(
                    command.item_id, command.expected_revision, cast(int, row["revision"])
                )
            if row["status"] not in ("offered", "call_list", "declined", "queued"):
                raise ClosureOfferNotFound(command.item_id)
            await release_item_slots(session, org, command.item_id, terminal="released")
            await session.execute(
                text(
                    "UPDATE request_engine.closure_offer_items SET status = 'resolved', "
                    "resolution = :resolution, resolution_note = :note, "
                    "resolved_by_principal_id = :principal, resolved_at = clock_timestamp(), "
                    "revision = revision + 1, updated_at = clock_timestamp() "
                    "WHERE organization_id = :org AND id = :item"
                ),
                {
                    "org": org,
                    "item": command.item_id,
                    "resolution": command.resolution,
                    "note": command.note,
                    "principal": command.principal_id,
                },
            )
            await append_audit(
                session,
                organization_id=org,
                principal_id=command.principal_id,
                command_name="booking.resolve_closure_offer",
                aggregate_kind="ClosureOfferItem",
                aggregate_id=command.item_id,
                idempotency_id=idempotency_id,
                details={"resolution": command.resolution, "previous_status": row["status"]},
            )
            await complete_idempotency(session, idempotency_id, {"item_id": str(command.item_id)})
            return await read_item(session, org, command.item_id)

    async def stop(self, command: StopClosureOffersCommand) -> ClosureOfferRun:
        org = command.organization_id
        async with tenant_transaction(self._session_factory, org) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=command.principal_id,
                capability="booking.stop_closure_offers",
                idempotency_key=command.idempotency_key,
                fingerprint=command_fingerprint(
                    "booking.stop_closure_offers", {"run_id": command.run_id}
                ),
            )
            if replay is None:
                found = (
                    await session.execute(
                        text(
                            "SELECT id FROM request_engine.closure_offer_runs "
                            "WHERE organization_id = :org AND id = :run FOR UPDATE"
                        ),
                        {"org": org, "run": command.run_id},
                    )
                ).scalar_one_or_none()
                if found is None:
                    raise ClosureOfferRunNotFound(command.run_id)
                stopped = await stop_run(session, org, command.run_id, "manual")
                await append_audit(
                    session,
                    organization_id=org,
                    principal_id=command.principal_id,
                    command_name="booking.stop_closure_offers",
                    aggregate_kind="ClosureOfferRun",
                    aggregate_id=command.run_id,
                    idempotency_id=idempotency_id,
                    details={"reason": "manual", "changed": stopped},
                )
                await complete_idempotency(session, idempotency_id, {"run_id": str(command.run_id)})
            return await read_run_in(session, org, command.run_id)


async def _read_closure(
    session: AsyncSession, org: UUID, command: StartClosureOffersCommand
) -> dict[str, object]:
    if command.closure_kind == "location_closed":
        sql = (
            "SELECT location_id, NULL::uuid AS resource_id, lower(during) AS start_at, "
            "upper(during) AS end_at FROM request_engine.location_hours_exceptions "
            "WHERE organization_id = :org AND id = :id AND active "
            "AND exception_kind = 'unavailable'"
        )
    else:
        sql = (
            "SELECT NULL::uuid AS location_id, resource_id, lower(during) AS start_at, "
            "upper(during) AS end_at FROM request_engine.schedule_exceptions "
            "WHERE organization_id = :org AND id = :id AND active "
            "AND exception_kind = 'unavailable'"
        )
    row = (
        (await session.execute(text(sql), {"org": org, "id": command.closure_id}))
        .mappings()
        .first()
    )
    if row is None:
        raise ClosureNotFound(command.closure_id)
    return dict(row)


async def _enqueue_items(
    session: AsyncSession, org: UUID, run_id: UUID, closure: dict[str, object]
) -> int:
    """Nearest appointment first; paced after whatever this organization already queued."""

    scope = (
        "AND r.location_id = :location_id"
        if closure["location_id"] is not None
        else """
        AND EXISTS (SELECT 1 FROM request_engine.capacity_claims c
                    WHERE c.organization_id = r.organization_id AND c.reservation_id = r.id
                      AND c.resource_id = :resource_id AND c.status = 'active'
                      AND c.during && tstzrange(:start_at, :end_at, '[)'))"""
    )
    rows = (
        (
            await session.execute(
                text(
                    """
                    SELECT r.id, r.subject_party_id, lower(r.during) AS start_at
                    FROM request_engine.reservations r
                    WHERE r.organization_id = :org AND r.status = 'confirmed'
                      AND r.during && tstzrange(:start_at, :end_at, '[)')
                      AND lower(r.during) > clock_timestamp()
                      -- An appointment another closure is already offering is not
                      -- offered twice at once.
                      AND NOT EXISTS (
                          SELECT 1 FROM request_engine.closure_offer_items o
                          WHERE o.organization_id = r.organization_id
                            AND o.reservation_id = r.id
                            AND o.status IN ('queued', 'offered'))
                    """
                    + scope
                    + " ORDER BY lower(r.during), r.id"
                ),
                {
                    "org": org,
                    "location_id": closure["location_id"],
                    "resource_id": closure["resource_id"],
                    "start_at": closure["start_at"],
                    "end_at": closure["end_at"],
                },
            )
        )
        .mappings()
        .all()
    )
    lane = cast(
        datetime,
        (
            await session.execute(
                text(
                    "SELECT GREATEST(clock_timestamp(), COALESCE(max(send_at), "
                    "clock_timestamp())) FROM request_engine.closure_offer_items "
                    "WHERE organization_id = :org AND status = 'queued'"
                ),
                {"org": org},
            )
        ).scalar_one(),
    )
    first = True
    for ordinal, row in enumerate(rows, start=1):
        item_id = cast(
            UUID,
            (
                await session.execute(
                    text(
                        "INSERT INTO request_engine.closure_offer_items (organization_id, "
                        "run_id, reservation_id, subject_party_id, original_start_at, ordinal, "
                        "send_at) VALUES (:org, :run, :rid, :subject, :start_at, :ordinal, "
                        ":send_at) RETURNING id"
                    ),
                    {
                        "org": org,
                        "run": run_id,
                        "rid": row["id"],
                        "subject": row["subject_party_id"],
                        "start_at": row["start_at"],
                        "ordinal": ordinal,
                        "send_at": lane,
                    },
                )
            ).scalar_one(),
        )
        send_at = lane + paced_offset(item_id, first=first)
        first = False
        lane = send_at
        await session.execute(
            text(
                "UPDATE request_engine.closure_offer_items SET send_at = :send_at "
                "WHERE organization_id = :org AND id = :item"
            ),
            {"org": org, "item": item_id, "send_at": send_at},
        )
        await schedule_action(
            session,
            organization_id=org,
            owner_module="booking",
            action_type=CLOSURE_OFFER_SEND_ACTION,
            action_version=CLOSURE_OFFER_ACTION_VERSION,
            subject_kind="ClosureOfferItem",
            subject_id=item_id,
            dedupe_key=f"booking:{CLOSURE_OFFER_SEND_ACTION}:{item_id}:v1",
            execute_at=send_at,
            payload={"item_id": str(item_id)},
        )
    return len(rows)


async def _set_item(
    session: AsyncSession,
    org: UUID,
    item_id: UUID,
    status: str,
    *,
    moved_to: datetime | None = None,
) -> None:
    await session.execute(
        text(
            "UPDATE request_engine.closure_offer_items SET status = :status, "
            "answered_at = COALESCE(answered_at, clock_timestamp()), "
            "moved_to_start_at = :moved_to, revision = revision + 1, "
            "updated_at = clock_timestamp() WHERE organization_id = :org AND id = :item"
        ),
        {"org": org, "item": item_id, "status": status, "moved_to": moved_to},
    )
