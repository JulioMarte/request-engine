"""Authoritative «esta cita es de otra persona» (``appointments_change_subject``).

READ/PLAN/LOCK/VALIDATE/WRITE/EMIT, one tenant transaction:

* LOCK the Reservation FOR UPDATE (same root and order as reschedule/cancel), then the
  new Party FOR SHARE, then the served guard's queue rows FOR SHARE;
* VALIDATE revision, ``confirmed``, not started, not served, not checked in, no live
  queue entry, an active Party of this organization that is not the current subject;
* WRITE subject + ``subject_changed_at`` + revision (time, claims, commitment and
  booked-by untouched), supersede the old subject's customer arrival estimate, append
  ``reservation_subject_changes`` and the audit record (old and new subject);
* EMIT ``reservation.subject_changed.v1`` (Communications re-plans reminders for the new
  subject and withdraws the old subject's pending ones).

The attendance answer is cleared by reading only responses after ``subject_changed_at``
(migration 0023); the append-only history is not deleted.
"""

from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.adapters.db.reservation_commands import (
    ensure_reservation_revision,
    read_reservation,
    reservation_from_json,
    reservation_to_json,
)
from request_engine.modules.booking.adapters.db.served_visit_guard import (
    ensure_reservation_not_served,
)
from request_engine.modules.booking.application.commands.change_reservation_subject import (
    ChangeReservationSubjectCommand,
)
from request_engine.modules.booking.application.errors import (
    ReservationAlreadyServed,
    ReservationNotChangeable,
    ReservationNotFound,
    SubjectPartyNotFound,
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

_CAPABILITY = "booking.change_reservation_subject"


class PostgresReservationSubjectCommands:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def change_reservation_subject(
        self, command: ChangeReservationSubjectCommand
    ) -> Reservation:
        fingerprint = command_fingerprint(
            _CAPABILITY,
            {
                "reservation_id": command.reservation_id,
                "subject_party_id": command.subject_party_id,
                "expected_revision": command.expected_revision,
                "reason": command.reason,
            },
        )
        org = command.organization_id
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
                            SELECT id, status, subject_party_id, revision,
                                   lower(during) AS start_at, clock_timestamp() AS db_now
                            FROM request_engine.reservations
                            WHERE organization_id = :org AND id = :reservation_id
                            FOR UPDATE
                            """
                        ),
                        {"org": org, "reservation_id": command.reservation_id},
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise ReservationNotFound(command.reservation_id)
            ensure_reservation_revision(row, command.reservation_id, command.expected_revision)
            old_subject = cast(UUID, row["subject_party_id"])
            await _require_new_subject(session, org, command.subject_party_id)
            if old_subject == command.subject_party_id:
                raise ReservationNotChangeable(command.reservation_id, "same_subject")
            if cast(str, row["status"]) != "confirmed":
                raise ReservationNotChangeable(command.reservation_id, "not_confirmed")
            if cast(datetime, row["start_at"]) <= cast(datetime, row["db_now"]):
                raise ReservationNotChangeable(command.reservation_id, "started")
            try:
                await ensure_reservation_not_served(session, org, command.reservation_id)
            except ReservationAlreadyServed:
                raise ReservationNotChangeable(command.reservation_id, "already_served") from None
            await _require_not_in_visit(session, org, command.reservation_id)

            await session.execute(
                text(
                    """
                    UPDATE request_engine.reservations
                    SET subject_party_id = :subject, subject_changed_at = clock_timestamp(),
                        revision = revision + 1, updated_at = clock_timestamp()
                    WHERE organization_id = :org AND id = :reservation_id
                    """
                ),
                {
                    "org": org,
                    "reservation_id": command.reservation_id,
                    "subject": command.subject_party_id,
                },
            )
            # «Llego en 10 minutos» was the old patient's word, not the new one's.
            await session.execute(
                text(
                    """
                    UPDATE request_engine.reservation_arrival_estimates
                    SET superseded_at = clock_timestamp()
                    WHERE organization_id = :org AND reservation_id = :reservation_id
                      AND superseded_at IS NULL AND source_kind = 'customer'
                    """
                ),
                {"org": org, "reservation_id": command.reservation_id},
            )
            await session.execute(
                text(
                    """
                    INSERT INTO request_engine.reservation_subject_changes (
                        organization_id, reservation_id, old_subject_party_id,
                        new_subject_party_id, changed_by_principal_id, reason
                    ) VALUES (:org, :reservation_id, :old, :new, :principal, :reason)
                    """
                ),
                {
                    "org": org,
                    "reservation_id": command.reservation_id,
                    "old": old_subject,
                    "new": command.subject_party_id,
                    "principal": command.principal_id,
                    "reason": command.reason,
                },
            )
            await append_audit(
                session,
                organization_id=org,
                principal_id=command.principal_id,
                command_name=_CAPABILITY,
                aggregate_kind="Reservation",
                aggregate_id=command.reservation_id,
                idempotency_id=idempotency_id,
                details={
                    "old_subject_party_id": str(old_subject),
                    "new_subject_party_id": str(command.subject_party_id),
                    "expected_revision": command.expected_revision,
                    "subject_authority": {"mode": "operator"},
                    "reason": command.reason,
                },
            )
            await append_outbox(
                session,
                organization_id=org,
                event_type="reservation.subject_changed.v1",
                aggregate_kind="Reservation",
                aggregate_id=command.reservation_id,
                payload={
                    "reservation_id": str(command.reservation_id),
                    "initiated_by": "business",
                },
            )
            reservation = await read_reservation(session, org, command.reservation_id)
            await complete_idempotency(
                session, idempotency_id, {"reservation": reservation_to_json(reservation)}
            )
            return reservation


async def _require_new_subject(session: AsyncSession, org: UUID, party_id: UUID) -> None:
    found = (
        await session.execute(
            text(
                "SELECT id FROM request_engine.parties "
                "WHERE organization_id = :org AND id = :party AND active FOR SHARE"
            ),
            {"org": org, "party": party_id},
        )
    ).scalar_one_or_none()
    if found is None:
        raise SubjectPartyNotFound(party_id)


async def _require_not_in_visit(session: AsyncSession, org: UUID, reservation_id: UUID) -> None:
    """A checked-in patient or a live queue entry is a person already at the desk."""

    row = (
        (
            await session.execute(
                text(
                    """
                    SELECT
                      EXISTS (SELECT 1 FROM request_engine.reservation_attendance
                              WHERE organization_id = :org AND reservation_id = :rid
                                AND status <> 'pending') AS attended,
                      EXISTS (SELECT 1 FROM request_engine.queue_entries
                              WHERE organization_id = :org AND reservation_id = :rid
                                AND status IN ('waiting', 'called', 'serving')) AS queued
                    """
                ),
                {"org": org, "rid": reservation_id},
            )
        )
        .mappings()
        .one()
    )
    if row["attended"]:
        raise ReservationNotChangeable(reservation_id, "checked_in")
    if row["queued"]:
        raise ReservationNotChangeable(reservation_id, "in_queue")
