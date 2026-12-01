"""Closure offers (T4): the paced send step, deadlines and delivery facts.

The send step of one item (scheduled at its paced ``send_at``, nearest appointment
first) plans advisory alternatives outside any lock, then in ONE tenant transaction:
item FOR UPDATE -> Reservation FOR UPDATE -> (per option, under a savepoint) the same
revalidation as reschedule (Resources, assignments, live claims, terms, fingerprint)
-> a CapacityHold with its claims (capacity triggers are the backstop). The hold is the
waitlist's mechanism: while active and unexpired it blocks the time for everybody else;
the accept command moves the Reservation into it.

Deadlines are ScheduledActions written in the same transaction: ``answer_due`` (no
answer -> staff call list) and ``holds_expire`` (holds released as ``expired``).
"""

import contextlib
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.adapters.db.commitment_commands import (
    RescheduleTarget,
    lock_reservation_row,
    validate_reschedule_target,
)
from request_engine.modules.booking.adapters.db.consented_change_port import option_parameters
from request_engine.modules.booking.adapters.db.slot_offer_capacity import (
    PostgresSlotOfferCapacity,
)
from request_engine.modules.booking.application.commands.reschedule_reservation import (
    RescheduleReservationCommand,
)
from request_engine.modules.booking.application.errors import CapacityHoldNotActive
from request_engine.modules.booking.application.queries.find_appointment_slots import (
    AppointmentAvailabilityReader,
    FindAppointmentSlotsQuery,
)
from request_engine.modules.booking.contracts.appointments import AppointmentSlot, ResourceChoice
from request_engine.modules.booking.contracts.closure_offers import (
    CLOSURE_OFFER_ACTION_VERSION,
    CLOSURE_OFFER_ANSWER_DUE_ACTION,
    CLOSURE_OFFER_HOLDS_EXPIRE_ACTION,
    ClosureOfferNoticeRequest,
    HeldAlternative,
    NightHours,
    NightHoursSource,
    WhatsAppWarningProbe,
)
from request_engine.modules.booking.contracts.slot_offer_capacity import ReleaseSlotOfferHold
from request_engine.modules.booking.domain.closure_hold_deadline import (
    DEFAULT_NIGHT,
    Night,
    hold_deadline,
)
from request_engine.modules.booking.domain.errors import BookingError
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.default_timezone import PLATFORM_DEFAULT_TIMEZONE
from request_engine.platform.scheduling.store import schedule_action
from request_engine.platform.security.inbound_contact import InboundContact

MAX_ALTERNATIVES = 3
_PER_DAY = 2
_SEARCH_DAYS = 21
_HOLD_MARGIN = timedelta(minutes=30)
# «1 h si el cierre es para mañana»: the closure starts within this horizon of the send.
_SOON = timedelta(hours=36)
_ANSWER_SOON = timedelta(hours=1)
_ANSWER_DEFAULT = timedelta(hours=3)


@dataclass(frozen=True, slots=True)
class _ItemInfo:
    item_id: UUID
    run_id: UUID
    status: str
    call_reason: str | None
    notice_task_id: UUID | None
    offered_at: datetime | None
    reservation_id: UUID
    original_start_at: datetime
    run_status: str
    run_created_at: datetime
    closure_id: UUID
    closure_start_at: datetime
    closure_end_at: datetime
    patient_reason: str | None
    hold_hours: int
    answer_minutes: int | None
    offering_version_id: UUID
    location_id: UUID | None
    primary_resource_id: UUID | None
    timezone: str
    # False when neither the Location nor the organization names a zone (``timezone`` is
    # then the platform default).
    timezone_known: bool = True


def option_payload(slot: AppointmentSlot) -> dict[str, object]:
    return option_parameters(slot)


def reschedule_command_from_option(
    option: dict[str, object],
    *,
    organization_id: UUID,
    principal_id: UUID,
    reservation_id: UUID,
    idempotency_key: str,
    expected_revision: int,
    allow_subject_override: bool = False,
    inbound_contact: InboundContact | None = None,
) -> RescheduleReservationCommand:
    resources = cast(list[dict[str, object]], option["resources"])
    return RescheduleReservationCommand(
        organization_id=organization_id,
        principal_id=principal_id,
        reservation_id=reservation_id,
        start_at=datetime.fromisoformat(cast(str, option["start_at"])),
        resources=tuple(
            ResourceChoice(
                requirement_id=UUID(cast(str, item["requirement_id"])),
                resource_id=UUID(cast(str, item["resource_id"])),
                resource_location_assignment_id=(
                    UUID(cast(str, item["resource_location_assignment_id"]))
                    if item.get("resource_location_assignment_id")
                    else None
                ),
                assignment_revision=cast(int | None, item.get("assignment_revision")),
                availability_revision=cast(int | None, item.get("availability_revision")),
            )
            for item in resources
        ),
        idempotency_key=idempotency_key,
        expected_revision=expected_revision,
        location_id=UUID(cast(str, option["location_id"])),
        expected_planned_duration_minutes=cast(int, option["planned_duration_minutes"]),
        expected_amount=Decimal(cast(str, option["amount"])),
        expected_currency=cast(str, option["currency"]),
        expected_location_operational_revision=cast(int, option["location_operational_revision"]),
        expected_configuration_fingerprint=cast(str, option["configuration_fingerprint"]),
        allow_subject_override=allow_subject_override,
        inbound_contact=inbound_contact,
    )


async def release_item_slots(
    session: AsyncSession, organization_id: UUID, item_id: UUID, *, terminal: str
) -> None:
    """Release every still-held alternative of an item (``released`` or ``expired``)."""

    rows = (
        await session.execute(
            text(
                "SELECT id, hold_id FROM request_engine.closure_offer_slots "
                "WHERE organization_id = :org AND item_id = :item AND status = 'held' "
                "ORDER BY ordinal FOR UPDATE"
            ),
            {"org": organization_id, "item": item_id},
        )
    ).all()
    capacity = PostgresSlotOfferCapacity()
    hold_status = "expired" if terminal == "expired" else "released"
    for slot_id, hold_id in rows:
        # Already terminal (another path released it): only the slot row moves.
        with contextlib.suppress(CapacityHoldNotActive):
            await capacity.release_slot_offer_hold(
                session,
                ReleaseSlotOfferHold(
                    organization_id=organization_id,
                    hold_id=cast(UUID, hold_id),
                    terminal_status="expired" if hold_status == "expired" else "released",
                ),
            )
        await session.execute(
            text(
                "UPDATE request_engine.closure_offer_slots SET status = :status, "
                "updated_at = clock_timestamp() WHERE organization_id = :org AND id = :id"
            ),
            {"org": organization_id, "id": slot_id, "status": terminal},
        )


async def move_item_to_call_list(
    session: AsyncSession, organization_id: UUID, item_id: UUID, reason: str
) -> None:
    await session.execute(
        text(
            "UPDATE request_engine.closure_offer_items SET status = 'call_list', "
            "call_reason = :reason, revision = revision + 1, updated_at = clock_timestamp() "
            "WHERE organization_id = :org AND id = :item"
        ),
        {"org": organization_id, "item": item_id, "reason": reason},
    )


async def stop_run(session: AsyncSession, organization_id: UUID, run_id: UUID, reason: str) -> bool:
    """Stop sending; the not-yet-sent items go to the staff call list. False if stopped."""

    stopped = (
        await session.execute(
            text(
                "UPDATE request_engine.closure_offer_runs SET status = 'stopped', "
                "stop_reason = :reason, stopped_at = clock_timestamp(), "
                "revision = revision + 1, updated_at = clock_timestamp() "
                "WHERE organization_id = :org AND id = :run AND status = 'active' RETURNING id"
            ),
            {"org": organization_id, "run": run_id, "reason": reason},
        )
    ).first()
    await session.execute(
        text(
            "UPDATE request_engine.closure_offer_items SET status = 'call_list', "
            "call_reason = 'sending_stopped', revision = revision + 1, "
            "updated_at = clock_timestamp() "
            "WHERE organization_id = :org AND run_id = :run AND status = 'queued'"
        ),
        {"org": organization_id, "run": run_id},
    )
    return stopped is not None


def answer_window(
    *, closure_start_at: datetime, now: datetime, answer_minutes: int | None
) -> timedelta:
    if answer_minutes is not None:
        return timedelta(minutes=answer_minutes)
    return _ANSWER_SOON if closure_start_at - now <= _SOON else _ANSWER_DEFAULT


def pick_alternatives(
    slots: Sequence[AppointmentSlot], timezone: str, *, exclude: Sequence[datetime] = ()
) -> list[AppointmentSlot]:
    """Earliest first, at most two per local day, never the same start twice."""

    zone = ZoneInfo(timezone)
    per_day: dict[str, int] = {}
    seen = set(exclude)
    picked: list[AppointmentSlot] = []
    for slot in sorted(slots, key=lambda value: value.start_at):
        day = slot.start_at.astimezone(zone).date().isoformat()
        if slot.start_at in seen or per_day.get(day, 0) >= _PER_DAY:
            continue
        per_day[day] = per_day.get(day, 0) + 1
        seen.add(slot.start_at)
        picked.append(slot)
    return picked


def paced_offset(item_id: UUID, *, first: bool) -> timedelta:
    """Deterministic anti-ban gap before an item's send: 0-30 s for the first, then
    60-120 s (30-60 per hour per organization number). Not a limit on any model call."""

    digest = int.from_bytes(hashlib.sha256(b"closure-offer:" + item_id.bytes).digest()[:8], "big")
    return timedelta(seconds=digest % 31) if first else timedelta(seconds=60 + digest % 61)


class PostgresClosureOfferWork:
    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        availability: AppointmentAvailabilityReader,
        worker_principal_id: UUID,
        warnings: WhatsAppWarningProbe | None = None,
        night: NightHoursSource | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._availability = availability
        self._principal = worker_principal_id
        self._warnings = warnings
        # The organization's quiet hours; without a source (or turned off) the default night.
        self._night = night

    async def prepare_send(
        self, organization_id: UUID, item_id: UUID
    ) -> ClosureOfferNoticeRequest | None:
        info = await self._read(organization_id, item_id)
        if info is None:
            return None
        if info.status != "queued":
            # A retried step whose notice was not recorded writes it again (deduped).
            if info.offered_at is not None and info.notice_task_id is None:
                return await self._existing_request(organization_id, info)
            return None
        if info.run_status != "active":
            async with tenant_transaction(self._session_factory, organization_id) as session:
                await self._queued_to_call_list(session, organization_id, item_id)
            return None
        if self._warnings is not None and await self._warnings.whatsapp_warning_since(
            organization_id, info.run_created_at
        ):
            async with tenant_transaction(self._session_factory, organization_id) as session:
                await stop_run(session, organization_id, info.run_id, "whatsapp_warning")
            return None
        candidates = await self._candidates(organization_id, info)
        night = await self._night.night_hours(organization_id) if self._night else None
        async with tenant_transaction(self._session_factory, organization_id) as session:
            return await self._hold_and_offer(session, organization_id, info, candidates, night)

    async def record_notice(
        self, organization_id: UUID, item_id: UUID, task_id: UUID | None
    ) -> None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            if task_id is None:
                await session.execute(
                    text(
                        "UPDATE request_engine.closure_offer_items SET status = 'call_list', "
                        "call_reason = 'not_delivered', revision = revision + 1, "
                        "updated_at = clock_timestamp() "
                        "WHERE organization_id = :org AND id = :item AND status = 'offered'"
                    ),
                    {"org": organization_id, "item": item_id},
                )
                return
            await session.execute(
                text(
                    "UPDATE request_engine.closure_offer_items SET notice_task_id = :task, "
                    "revision = revision + 1, updated_at = clock_timestamp() "
                    "WHERE organization_id = :org AND id = :item AND notice_task_id IS NULL"
                ),
                {"org": organization_id, "item": item_id, "task": task_id},
            )

    async def answer_due(self, organization_id: UUID, item_id: UUID) -> None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            status = await self._lock_status(session, organization_id, item_id)
            if status == "offered":
                await move_item_to_call_list(session, organization_id, item_id, "no_answer")

    async def holds_expire(self, organization_id: UUID, item_id: UUID) -> None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            status = await self._lock_status(session, organization_id, item_id)
            if status is None:
                return
            await release_item_slots(session, organization_id, item_id, terminal="expired")
            if status == "offered":
                await move_item_to_call_list(session, organization_id, item_id, "no_answer")

    async def record_delivery(
        self, organization_id: UUID, task_id: UUID, *, delivered: bool
    ) -> None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            if delivered:
                await session.execute(
                    text(
                        "UPDATE request_engine.closure_offer_items "
                        "SET delivered_at = COALESCE(delivered_at, clock_timestamp()), "
                        "revision = revision + 1, updated_at = clock_timestamp() "
                        "WHERE organization_id = :org AND notice_task_id = :task "
                        "AND delivered_at IS NULL"
                    ),
                    {"org": organization_id, "task": task_id},
                )
                return
            await session.execute(
                text(
                    "UPDATE request_engine.closure_offer_items "
                    "SET delivery_failed_at = COALESCE(delivery_failed_at, clock_timestamp()), "
                    "status = CASE WHEN status = 'offered' THEN 'call_list' ELSE status END, "
                    "call_reason = CASE WHEN status = 'offered' THEN 'not_delivered' "
                    "ELSE call_reason END, revision = revision + 1, "
                    "updated_at = clock_timestamp() "
                    "WHERE organization_id = :org AND notice_task_id = :task "
                    "AND delivery_failed_at IS NULL"
                ),
                {"org": organization_id, "task": task_id},
            )

    async def enrolled_reservations(
        self, organization_id: UUID, closure_id: UUID
    ) -> frozenset[UUID]:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT i.reservation_id FROM request_engine.closure_offer_items i "
                        "JOIN request_engine.closure_offer_runs r ON r.organization_id = "
                        "i.organization_id AND r.id = i.run_id "
                        "WHERE i.organization_id = :org AND r.closure_id = :closure"
                    ),
                    {"org": organization_id, "closure": closure_id},
                )
            ).all()
        return frozenset(cast(UUID, row[0]) for row in rows)

    # ------------------------------------------------------------------------------

    async def _read(self, organization_id: UUID, item_id: UUID) -> _ItemInfo | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            row = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT i.id, i.run_id, i.status, i.call_reason, i.notice_task_id,
                                   i.offered_at, i.reservation_id, i.original_start_at,
                                   r.status AS run_status, r.created_at AS run_created_at,
                                   r.closure_id, r.closure_start_at, r.closure_end_at,
                                   r.patient_reason, r.hold_hours, r.answer_minutes,
                                   res.offering_version_id, res.location_id,
                                   (SELECT c.resource_id FROM request_engine.capacity_claims c
                                    WHERE c.organization_id = res.organization_id
                                      AND c.reservation_id = res.id AND c.status = 'active'
                                    ORDER BY c.requirement_id LIMIT 1) AS primary_resource_id,
                                   COALESCE(
                                     (SELECT l.timezone FROM request_engine.locations l
                                      WHERE l.organization_id = res.organization_id
                                        AND l.id = res.location_id),
                                     (SELECT o.default_timezone FROM request_engine.organizations o
                                      WHERE o.id = res.organization_id),
                                     :platform_default_timezone) AS timezone,
                                   EXISTS (
                                     SELECT 1 FROM request_engine.locations l
                                      WHERE l.organization_id = res.organization_id
                                        AND l.id = res.location_id) OR EXISTS (
                                     SELECT 1 FROM request_engine.organizations o
                                      WHERE o.id = res.organization_id
                                        AND o.default_timezone IS NOT NULL)
                                     AS timezone_known
                            FROM request_engine.closure_offer_items i
                            JOIN request_engine.closure_offer_runs r
                              ON r.organization_id = i.organization_id AND r.id = i.run_id
                            JOIN request_engine.reservations res
                              ON res.organization_id = i.organization_id
                             AND res.id = i.reservation_id
                            WHERE i.organization_id = :org AND i.id = :item
                            """
                        ),
                        {
                            "org": organization_id,
                            "item": item_id,
                            "platform_default_timezone": PLATFORM_DEFAULT_TIMEZONE,
                        },
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        return _ItemInfo(
            item_id=cast(UUID, row["id"]),
            run_id=cast(UUID, row["run_id"]),
            status=cast(str, row["status"]),
            call_reason=cast(str | None, row["call_reason"]),
            notice_task_id=cast(UUID | None, row["notice_task_id"]),
            offered_at=cast(datetime | None, row["offered_at"]),
            reservation_id=cast(UUID, row["reservation_id"]),
            original_start_at=cast(datetime, row["original_start_at"]),
            run_status=cast(str, row["run_status"]),
            run_created_at=cast(datetime, row["run_created_at"]),
            closure_id=cast(UUID, row["closure_id"]),
            closure_start_at=cast(datetime, row["closure_start_at"]),
            closure_end_at=cast(datetime, row["closure_end_at"]),
            patient_reason=cast(str | None, row["patient_reason"]),
            hold_hours=cast(int, row["hold_hours"]),
            answer_minutes=cast(int | None, row["answer_minutes"]),
            offering_version_id=cast(UUID, row["offering_version_id"]),
            location_id=cast(UUID | None, row["location_id"]),
            primary_resource_id=cast(UUID | None, row["primary_resource_id"]),
            timezone=cast(str, row["timezone"]),
            timezone_known=cast(bool, row["timezone_known"]),
        )

    async def _candidates(self, organization_id: UUID, info: _ItemInfo) -> list[AppointmentSlot]:
        now = datetime.now(UTC)
        window_start = max(info.closure_end_at, now + timedelta(hours=1))
        window_end = window_start + timedelta(days=_SEARCH_DAYS)

        async def search(resource_id: UUID | None) -> tuple[AppointmentSlot, ...]:
            try:
                return await self._availability.find_slots(
                    FindAppointmentSlotsQuery(
                        organization_id=organization_id,
                        offering_version_id=info.offering_version_id,
                        window_start=window_start,
                        window_end=window_end,
                        location_id=info.location_id,
                        resource_id=resource_id,
                        limit=60,
                    )
                )
            except (BookingError, ValueError):
                return ()

        # The same professional first (the patient chose her), then anyone qualified.
        same = pick_alternatives(await search(info.primary_resource_id), info.timezone)
        if len(same) >= 2 * MAX_ALTERNATIVES or info.primary_resource_id is None:
            return same
        others = pick_alternatives(
            await search(None), info.timezone, exclude=[slot.start_at for slot in same]
        )
        return same + others

    async def _hold_and_offer(
        self,
        session: AsyncSession,
        organization_id: UUID,
        info: _ItemInfo,
        candidates: Sequence[AppointmentSlot],
        night: NightHours | None,
    ) -> ClosureOfferNoticeRequest | None:
        status = await self._lock_status(session, organization_id, info.item_id)
        if status != "queued":
            return None
        run_status = (
            await session.execute(
                text(
                    "SELECT status FROM request_engine.closure_offer_runs "
                    "WHERE organization_id = :org AND id = :run FOR SHARE"
                ),
                {"org": organization_id, "run": info.run_id},
            )
        ).scalar_one()
        if run_status != "active":
            await self._queued_to_call_list(session, organization_id, info.item_id)
            return None
        reservation = await lock_reservation_row(session, organization_id, info.reservation_id)
        now = cast(datetime, (await session.execute(text("SELECT clock_timestamp()"))).scalar_one())
        if (
            cast(str, reservation["status"]) != "confirmed"
            or cast(datetime, reservation["start_at"]) != info.original_start_at
            or info.original_start_at <= now
        ):
            await session.execute(
                text(
                    "UPDATE request_engine.closure_offer_items SET status = 'skipped', "
                    "revision = revision + 1, updated_at = clock_timestamp() "
                    "WHERE organization_id = :org AND id = :item"
                ),
                {"org": organization_id, "item": info.item_id},
            )
            return None

        # Never while the patient sleeps: ``hold_hours`` after the offer, moved past the
        # night and the first hours of the morning (``domain/closure_hold_deadline``).
        hold_until = hold_deadline(
            offered_at=now,
            hold_hours=info.hold_hours,
            timezone=_local_timezone(info, night),
            night=Night(night.start, night.end) if night is not None else DEFAULT_NIGHT,
            fallback_timezone=PLATFORM_DEFAULT_TIMEZONE,
        )
        held: list[tuple[AppointmentSlot, UUID]] = []
        for slot in candidates:
            if len(held) == MAX_ALTERNATIVES:
                break
            # Never hold a time that starts before the hold could reasonably end.
            expires_at = min(hold_until, slot.start_at - _HOLD_MARGIN)
            if expires_at <= now + timedelta(minutes=5):
                continue
            option = option_payload(slot)
            command = reschedule_command_from_option(
                option,
                organization_id=organization_id,
                principal_id=self._principal,
                reservation_id=info.reservation_id,
                idempotency_key=f"closure-offer-hold:{info.item_id}",
                expected_revision=cast(int, reservation["revision"]),
            )
            try:
                async with session.begin_nested():
                    target = await validate_reschedule_target(session, command, reservation)
                    hold_id = await _insert_hold(
                        session, organization_id, reservation, command, target, expires_at
                    )
            except BookingError:
                continue  # the option went stale between planning and holding
            except IntegrityError as exc:
                if getattr(exc.orig, "sqlstate", None) in {"23P01", "23514"}:
                    continue  # capacity backstop: somebody took it meanwhile
                raise
            held.append((slot, hold_id))

        holds_expire_at = (
            min(min(hold_until, slot.start_at - _HOLD_MARGIN) for slot, _ in held) if held else None
        )
        answer_due_at = now + answer_window(
            closure_start_at=info.closure_start_at, now=now, answer_minutes=info.answer_minutes
        )
        if holds_expire_at is not None:
            answer_due_at = min(answer_due_at, holds_expire_at)
        for ordinal, (slot, hold_id) in enumerate(held, start=1):
            await session.execute(
                text(
                    """
                    INSERT INTO request_engine.closure_offer_slots (
                        organization_id, item_id, ordinal, hold_id, start_at, end_at, option
                    ) VALUES (:org, :item, :ordinal, :hold, :start_at, :end_at,
                              CAST(:option AS jsonb))
                    """
                ),
                {
                    "org": organization_id,
                    "item": info.item_id,
                    "ordinal": ordinal,
                    "hold": hold_id,
                    "start_at": slot.start_at,
                    "end_at": slot.end_at,
                    "option": json.dumps(option_payload(slot), default=str),
                },
            )
        await session.execute(
            text(
                """
                UPDATE request_engine.closure_offer_items
                SET status = CASE WHEN :held THEN 'offered' ELSE 'call_list' END,
                    call_reason = CASE WHEN :held THEN NULL ELSE 'no_alternatives' END,
                    offered_at = :now, answer_due_at = :answer_due_at,
                    holds_expire_at = :holds_expire_at,
                    revision = revision + 1, updated_at = clock_timestamp()
                WHERE organization_id = :org AND id = :item
                """
            ),
            {
                "org": organization_id,
                "item": info.item_id,
                "held": bool(held),
                "now": now,
                "answer_due_at": answer_due_at,
                "holds_expire_at": holds_expire_at,
            },
        )
        if held:
            assert holds_expire_at is not None
            for action, execute_at in (
                (CLOSURE_OFFER_ANSWER_DUE_ACTION, answer_due_at),
                (CLOSURE_OFFER_HOLDS_EXPIRE_ACTION, holds_expire_at),
            ):
                await schedule_action(
                    session,
                    organization_id=organization_id,
                    owner_module="booking",
                    action_type=action,
                    action_version=CLOSURE_OFFER_ACTION_VERSION,
                    subject_kind="ClosureOfferItem",
                    subject_id=info.item_id,
                    dedupe_key=f"booking:{action}:{info.item_id}:v1",
                    execute_at=execute_at,
                    payload={"item_id": str(info.item_id)},
                )
        return ClosureOfferNoticeRequest(
            organization_id=organization_id,
            run_id=info.run_id,
            item_id=info.item_id,
            reservation_id=info.reservation_id,
            closure_id=info.closure_id,
            closure_start_at=info.closure_start_at,
            closure_end_at=info.closure_end_at,
            patient_reason=info.patient_reason,
            alternatives=tuple(
                HeldAlternative(ordinal=ordinal, start_at=slot.start_at, end_at=slot.end_at)
                for ordinal, (slot, _) in enumerate(held, start=1)
            ),
            holds_expire_at=holds_expire_at,
            answer_due_at=answer_due_at if held else None,
        )

    async def _existing_request(
        self, organization_id: UUID, info: _ItemInfo
    ) -> ClosureOfferNoticeRequest:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            "SELECT s.ordinal, s.start_at, s.end_at, i.holds_expire_at, "
                            "i.answer_due_at FROM request_engine.closure_offer_items i "
                            "LEFT JOIN request_engine.closure_offer_slots s ON "
                            "s.organization_id = i.organization_id AND s.item_id = i.id "
                            "WHERE i.organization_id = :org AND i.id = :item ORDER BY s.ordinal"
                        ),
                        {"org": organization_id, "item": info.item_id},
                    )
                )
                .mappings()
                .all()
            )
        first = rows[0]
        return ClosureOfferNoticeRequest(
            organization_id=organization_id,
            run_id=info.run_id,
            item_id=info.item_id,
            reservation_id=info.reservation_id,
            closure_id=info.closure_id,
            closure_start_at=info.closure_start_at,
            closure_end_at=info.closure_end_at,
            patient_reason=info.patient_reason,
            alternatives=tuple(
                HeldAlternative(
                    ordinal=cast(int, row["ordinal"]),
                    start_at=cast(datetime, row["start_at"]),
                    end_at=cast(datetime, row["end_at"]),
                )
                for row in rows
                if row["ordinal"] is not None
            ),
            holds_expire_at=cast(datetime | None, first["holds_expire_at"]),
            answer_due_at=cast(datetime | None, first["answer_due_at"]),
        )

    async def _lock_status(
        self, session: AsyncSession, organization_id: UUID, item_id: UUID
    ) -> str | None:
        return cast(
            str | None,
            (
                await session.execute(
                    text(
                        "SELECT status FROM request_engine.closure_offer_items "
                        "WHERE organization_id = :org AND id = :item FOR UPDATE"
                    ),
                    {"org": organization_id, "item": item_id},
                )
            ).scalar_one_or_none(),
        )

    async def _queued_to_call_list(
        self, session: AsyncSession, organization_id: UUID, item_id: UUID
    ) -> None:
        await session.execute(
            text(
                "UPDATE request_engine.closure_offer_items SET status = 'call_list', "
                "call_reason = 'sending_stopped', revision = revision + 1, "
                "updated_at = clock_timestamp() "
                "WHERE organization_id = :org AND id = :item AND status = 'queued'"
            ),
            {"org": organization_id, "item": item_id},
        )


def _local_timezone(info: _ItemInfo, night: NightHours | None) -> str:
    """The appointment's Location (else the organization) clock; when neither is set the
    organization's own quiet-hours timezone, else the platform default."""

    if not info.timezone_known and night is not None and night.timezone:
        return night.timezone
    return info.timezone


async def _insert_hold(
    session: AsyncSession,
    organization_id: UUID,
    reservation: RowMapping,
    command: RescheduleReservationCommand,
    target: RescheduleTarget,
    expires_at: datetime,
) -> UUID:
    hold_id = cast(
        UUID,
        (
            await session.execute(
                text(
                    """
                    INSERT INTO request_engine.capacity_holds (
                        organization_id, offering_version_id, subject_party_id, location_id,
                        during, expires_at
                    ) VALUES (:org, :ovid, :subject, :location,
                              tstzrange(:start_at, :end_at, '[)'), :expires_at)
                    RETURNING id
                    """
                ),
                {
                    "org": organization_id,
                    "ovid": reservation["offering_version_id"],
                    "subject": reservation["subject_party_id"],
                    "location": command.location_id,
                    "start_at": target.start_at,
                    "end_at": target.end_at,
                    "expires_at": expires_at,
                },
            )
        ).scalar_one(),
    )
    for requirement_id, requirement in sorted(
        target.requirements.items(), key=lambda item: item[1].ordinal
    ):
        await session.execute(
            text(
                """
                INSERT INTO request_engine.capacity_claims (
                    organization_id, resource_id, requirement_id, hold_id,
                    resource_location_assignment_id, during, quantity
                ) VALUES (:org, :resource, :requirement, :hold, :assignment,
                          tstzrange(:start_at, :end_at, '[)'), :quantity)
                """
            ),
            {
                "org": organization_id,
                "resource": target.choices[requirement_id].resource_id,
                "requirement": requirement_id,
                "hold": hold_id,
                "assignment": target.selected[requirement_id].id,
                "start_at": target.start_at,
                "end_at": target.end_at,
                "quantity": requirement.quantity,
            },
        )
    return hold_id
