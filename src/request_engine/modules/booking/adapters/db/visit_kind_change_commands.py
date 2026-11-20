"""Authoritative visit-kind correction (``appointments_change_visit_kind``).

READ/PLAN/LOCK/VALIDATE/WRITE/EMIT, one tenant transaction:

* LOCK the Reservation FOR UPDATE (same root and order as reschedule/cancel/change
  subject), then the served guard's queue rows FOR SHARE;
* VALIDATE revision, a different kind, ``confirmed``, not started, not served, not
  checked in and no live queue entry (queue admission reads ``visit_kind`` under the
  Reservation's FOR SHARE lock to decide the ``visitor`` priority once, at arrival;
  after that the desk moves the turn with ``queue.set_priority``);
* WRITE ``visit_kind`` + revision (time, claims, subject, commitment and booked-by
  untouched) and the audit record (old and new kind, the staff's internal reason);
* EMIT ``reservation.visit_kind_changed.v1`` (old and new kind, no personal text).
"""

from datetime import datetime
from typing import cast

from sqlalchemy import text

from request_engine.modules.booking.adapters.db.reservation_commands import (
    ensure_reservation_revision,
    read_reservation,
    reservation_from_json,
    reservation_to_json,
)
from request_engine.modules.booking.adapters.db.served_visit_guard import (
    ensure_reservation_not_in_visit,
    ensure_reservation_not_served,
)
from request_engine.modules.booking.application.commands.change_reservation_visit_kind import (
    ChangeReservationVisitKindCommand,
)
from request_engine.modules.booking.application.errors import (
    ReservationAlreadyServed,
    ReservationNotChangeable,
    ReservationNotFound,
)
from request_engine.modules.booking.contracts.appointments import Reservation
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.outbox.postgres import append_outbox

_CAPABILITY = "booking.change_reservation_visit_kind"
_CHANGE = "visit kind"


class PostgresReservationVisitKindCommands:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def change_reservation_visit_kind(
        self, command: ChangeReservationVisitKindCommand
    ) -> Reservation:
        fingerprint = command_fingerprint(
            _CAPABILITY,
            {
                "reservation_id": command.reservation_id,
                "visit_kind": command.visit_kind,
                "expected_revision": command.expected_revision,
                "reason": command.reason,
            },
        )
        org = command.organization_id
        rid = command.reservation_id
        async with tenant_transaction(self._session_factory, org) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=command.principal_id,
                capability=_CAPABILITY,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return reservation_from_json(cast(dict[str, object], replay["reservation"]))

            row = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT id, status, visit_kind, revision,
                                   lower(during) AS start_at, clock_timestamp() AS db_now
                            FROM request_engine.reservations
                            WHERE organization_id = :org AND id = :reservation_id
                            FOR UPDATE
                            """
                        ),
                        {"org": org, "reservation_id": rid},
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise ReservationNotFound(rid)
            ensure_reservation_revision(row, rid, command.expected_revision)
            old_kind = cast(str, row["visit_kind"])
            if old_kind == command.visit_kind:
                raise ReservationNotChangeable(rid, "same_kind", change=_CHANGE)
            if cast(str, row["status"]) != "confirmed":
                raise ReservationNotChangeable(rid, "not_confirmed", change=_CHANGE)
            if cast(datetime, row["start_at"]) <= cast(datetime, row["db_now"]):
                raise ReservationNotChangeable(rid, "started", change=_CHANGE)
            try:
                await ensure_reservation_not_served(session, org, rid)
            except ReservationAlreadyServed:
                raise ReservationNotChangeable(rid, "already_served", change=_CHANGE) from None
            await ensure_reservation_not_in_visit(session, org, rid, change=_CHANGE)

            await session.execute(
                text(
                    """
                    UPDATE request_engine.reservations
                    SET visit_kind = :kind, revision = revision + 1,
                        updated_at = clock_timestamp()
                    WHERE organization_id = :org AND id = :reservation_id
                    """
                ),
                {"org": org, "reservation_id": rid, "kind": command.visit_kind},
            )
            await append_audit(
                session,
                organization_id=org,
                principal_id=command.principal_id,
                command_name=_CAPABILITY,
                aggregate_kind="Reservation",
                aggregate_id=rid,
                idempotency_id=idempotency_id,
                details={
                    "old_visit_kind": old_kind,
                    "new_visit_kind": command.visit_kind,
                    "expected_revision": command.expected_revision,
                    "reason": command.reason,
                },
            )
            await append_outbox(
                session,
                organization_id=org,
                event_type="reservation.visit_kind_changed.v1",
                aggregate_kind="Reservation",
                aggregate_id=rid,
                payload={
                    "reservation_id": str(rid),
                    "old_visit_kind": old_kind,
                    "new_visit_kind": command.visit_kind,
                    "initiated_by": "business",
                },
            )
            reservation = await read_reservation(session, org, rid)
            await complete_idempotency(
                session, idempotency_id, {"reservation": reservation_to_json(reservation)}
            )
            return reservation
