"""Closure offer progress for staff (counts, call list) and the patient's own offer."""

from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.adapters.db.subject_authority import require_subject_authority
from request_engine.modules.booking.application.authority import MANAGE_APPOINTMENT_SCOPE
from request_engine.modules.booking.application.closure_offers import (
    ClosureOfferCounts,
    ClosureOfferItem,
    ClosureOfferRun,
    ClosureOfferSlot,
    PatientClosureOffer,
)
from request_engine.modules.booking.application.errors import (
    ClosureOfferNotFound,
    ClosureOfferRunNotFound,
    ReservationNotFound,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.security.inbound_contact import InboundContact

_RUN_SELECT = """
SELECT r.*,
       (SELECT min(i.send_at) FROM request_engine.closure_offer_items i
        WHERE i.organization_id = r.organization_id AND i.run_id = r.id
          AND i.status = 'queued') AS next_send_at,
       c.*
FROM request_engine.closure_offer_runs r
CROSS JOIN LATERAL (
    SELECT count(*) AS total,
           count(*) FILTER (WHERE i.status = 'queued') AS queued,
           count(*) FILTER (WHERE i.offered_at IS NOT NULL) AS sent,
           count(*) FILTER (WHERE i.delivered_at IS NOT NULL) AS delivered,
           count(*) FILTER (WHERE i.answered_at IS NOT NULL) AS answered,
           count(*) FILTER (WHERE i.status = 'moved') AS moved,
           count(*) FILTER (WHERE i.status = 'declined') AS declined,
           count(*) FILTER (WHERE i.status = 'call_list') AS call_list,
           count(*) FILTER (WHERE i.status = 'resolved') AS resolved,
           count(*) FILTER (WHERE i.status = 'skipped') AS skipped
    FROM request_engine.closure_offer_items i
    WHERE i.organization_id = r.organization_id AND i.run_id = r.id
) c
"""

# Staff call list: the patient's name and the number to call (own number first).
_ITEM_SELECT = """
SELECT i.*, p.display_name AS subject_display_name,
       (SELECT cp.normalized_value FROM request_engine.party_contact_points cp
        WHERE cp.organization_id = i.organization_id AND cp.party_id = i.subject_party_id
          AND cp.channel IN ('whatsapp', 'phone') AND cp.active
        ORDER BY (cp.belongs_to_party_id IS NULL) DESC, cp.verified DESC, cp.created_at
        LIMIT 1) AS contact_value
FROM request_engine.closure_offer_items i
JOIN request_engine.parties p
  ON p.organization_id = i.organization_id AND p.id = i.subject_party_id
"""


def _run(row: RowMapping) -> ClosureOfferRun:
    return ClosureOfferRun(
        id=cast(UUID, row["id"]),
        revision=cast(int, row["revision"]),
        closure_kind=cast(str, row["closure_kind"]),
        closure_id=cast(UUID, row["closure_id"]),
        location_id=cast(UUID | None, row["location_id"]),
        resource_id=cast(UUID | None, row["resource_id"]),
        closure_start_at=cast(datetime, row["closure_start_at"]),
        closure_end_at=cast(datetime, row["closure_end_at"]),
        patient_reason=cast(str | None, row["patient_reason"]),
        hold_hours=cast(int, row["hold_hours"]),
        answer_minutes=cast(int | None, row["answer_minutes"]),
        status=cast(str, row["status"]),
        stop_reason=cast(str | None, row["stop_reason"]),
        triggered_by_principal_id=cast(UUID, row["triggered_by_principal_id"]),
        created_at=cast(datetime, row["created_at"]),
        next_send_at=cast(datetime | None, row["next_send_at"]),
        counts=ClosureOfferCounts(
            **{
                key: int(cast(int, row[key]))
                for key in (
                    "total",
                    "queued",
                    "sent",
                    "delivered",
                    "answered",
                    "moved",
                    "declined",
                    "call_list",
                    "resolved",
                    "skipped",
                )
            }
        ),
    )


async def _slots(
    session: AsyncSession, org: UUID, item_ids: list[UUID]
) -> dict[UUID, tuple[ClosureOfferSlot, ...]]:
    if not item_ids:
        return {}
    rows = (
        await session.execute(
            text(
                "SELECT item_id, ordinal, start_at, end_at, status "
                "FROM request_engine.closure_offer_slots WHERE organization_id = :org "
                "AND item_id = ANY(CAST(:ids AS uuid[])) ORDER BY item_id, ordinal"
            ),
            {"org": org, "ids": [str(value) for value in item_ids]},
        )
    ).all()
    grouped: dict[UUID, list[ClosureOfferSlot]] = {}
    for item_id, ordinal, start_at, end_at, status in rows:
        grouped.setdefault(cast(UUID, item_id), []).append(
            ClosureOfferSlot(
                slot=cast(int, ordinal),
                start_at=cast(datetime, start_at),
                end_at=cast(datetime, end_at),
                status=cast(str, status),
            )
        )
    return {key: tuple(value) for key, value in grouped.items()}


def _item(row: RowMapping, slots: tuple[ClosureOfferSlot, ...]) -> ClosureOfferItem:
    return ClosureOfferItem(
        id=cast(UUID, row["id"]),
        revision=cast(int, row["revision"]),
        run_id=cast(UUID, row["run_id"]),
        reservation_id=cast(UUID, row["reservation_id"]),
        subject_party_id=cast(UUID, row["subject_party_id"]),
        subject_display_name=cast(str, row["subject_display_name"]),
        contact_value=cast(str | None, row["contact_value"]),
        original_start_at=cast(datetime, row["original_start_at"]),
        status=cast(str, row["status"]),
        call_reason=cast(str | None, row["call_reason"]),
        send_at=cast(datetime, row["send_at"]),
        offered_at=cast(datetime | None, row["offered_at"]),
        answer_due_at=cast(datetime | None, row["answer_due_at"]),
        holds_expire_at=cast(datetime | None, row["holds_expire_at"]),
        delivered_at=cast(datetime | None, row["delivered_at"]),
        delivery_failed_at=cast(datetime | None, row["delivery_failed_at"]),
        answered_at=cast(datetime | None, row["answered_at"]),
        moved_to_start_at=cast(datetime | None, row["moved_to_start_at"]),
        resolution=cast(str | None, row["resolution"]),
        resolution_note=cast(str | None, row["resolution_note"]),
        resolved_at=cast(datetime | None, row["resolved_at"]),
        notice_task_id=cast(UUID | None, row["notice_task_id"]),
        slots=slots,
    )


async def read_run_in(session: AsyncSession, org: UUID, run_id: UUID) -> ClosureOfferRun:
    row = (
        (
            await session.execute(
                text(_RUN_SELECT + " WHERE r.organization_id = :org AND r.id = :run"),
                {"org": org, "run": run_id},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise ClosureOfferRunNotFound(run_id)
    return _run(row)


async def read_item(session: AsyncSession, org: UUID, item_id: UUID) -> ClosureOfferItem:
    row = (
        (
            await session.execute(
                text(_ITEM_SELECT + " WHERE i.organization_id = :org AND i.id = :item"),
                {"org": org, "item": item_id},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise ClosureOfferNotFound(item_id)
    slots = await _slots(session, org, [item_id])
    return _item(row, slots.get(item_id, ()))


class PostgresClosureOfferReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def list_runs(self, organization_id: UUID, *, limit: int) -> tuple[ClosureOfferRun, ...]:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            _RUN_SELECT
                            + " WHERE r.organization_id = :org"
                            + " ORDER BY r.created_at DESC LIMIT :limit"
                        ),
                        {"org": organization_id, "limit": limit},
                    )
                )
                .mappings()
                .all()
            )
        return tuple(_run(row) for row in rows)

    async def read_run(
        self, organization_id: UUID, run_id: UUID
    ) -> tuple[ClosureOfferRun, tuple[ClosureOfferItem, ...]]:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            run = await read_run_in(session, organization_id, run_id)
            rows = (
                (
                    await session.execute(
                        text(
                            _ITEM_SELECT
                            + " WHERE i.organization_id = :org AND i.run_id = :run"
                            + " ORDER BY i.ordinal"
                        ),
                        {"org": organization_id, "run": run_id},
                    )
                )
                .mappings()
                .all()
            )
            slots = await _slots(session, organization_id, [cast(UUID, row["id"]) for row in rows])
        return run, tuple(_item(row, slots.get(cast(UUID, row["id"]), ())) for row in rows)

    async def patient_offer(
        self,
        organization_id: UUID,
        *,
        principal_id: UUID,
        reservation_id: UUID,
        allow_subject_override: bool,
        inbound_contact: InboundContact | None,
    ) -> PatientClosureOffer:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            subject = (
                await session.execute(
                    text(
                        "SELECT subject_party_id FROM request_engine.reservations "
                        "WHERE organization_id = :org AND id = :rid"
                    ),
                    {"org": organization_id, "rid": reservation_id},
                )
            ).scalar_one_or_none()
            if subject is None:
                raise ReservationNotFound(reservation_id)
            await require_subject_authority(
                session,
                organization_id=organization_id,
                principal_id=principal_id,
                subject_party_id=cast(UUID, subject),
                scope_key=MANAGE_APPOINTMENT_SCOPE,
                allow_operator_override=allow_subject_override,
                inbound_contact=inbound_contact,
                reservation_id=reservation_id,
            )
            row = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT i.id, i.status, i.answer_due_at, i.holds_expire_at,
                                   r.closure_start_at, r.closure_end_at, r.patient_reason
                            FROM request_engine.closure_offer_items i
                            JOIN request_engine.closure_offer_runs r
                              ON r.organization_id = i.organization_id AND r.id = i.run_id
                            WHERE i.organization_id = :org AND i.reservation_id = :rid
                              AND i.status <> 'skipped' AND i.offered_at IS NOT NULL
                            ORDER BY i.created_at DESC LIMIT 1
                            """
                        ),
                        {"org": organization_id, "rid": reservation_id},
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise ClosureOfferNotFound(reservation_id)
            item_id = cast(UUID, row["id"])
            slots = await _slots(session, organization_id, [item_id])
        return PatientClosureOffer(
            item_id=item_id,
            reservation_id=reservation_id,
            status=cast(str, row["status"]),
            closure_start_at=cast(datetime, row["closure_start_at"]),
            closure_end_at=cast(datetime, row["closure_end_at"]),
            patient_reason=cast(str | None, row["patient_reason"]),
            answer_due_at=cast(datetime | None, row["answer_due_at"]),
            holds_expire_at=cast(datetime | None, row["holds_expire_at"]),
            slots=slots.get(item_id, ()),
        )
