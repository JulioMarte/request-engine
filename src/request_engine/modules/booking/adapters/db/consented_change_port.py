from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.engine import RowMapping

from request_engine.modules.booking.adapters.db.appointment_availability_reader import (
    PostgresAppointmentAvailabilityReader,
)
from request_engine.modules.booking.adapters.db.capacity_error_boundary import (
    CapacitySafeBookingCommitmentCommands,
    CapacitySafeReservationCommands,
)
from request_engine.modules.booking.application.commands.cancel_reservation import (
    CancelReservationCommand,
    cancel_reservation,
)
from request_engine.modules.booking.application.commands.reschedule_reservation import (
    RescheduleReservationCommand,
    reschedule_reservation,
)
from request_engine.modules.booking.application.errors import (
    AppointmentOptionExpired,
    AppointmentOptionInvalid,
    AppointmentOptionStale,
    AppointmentUnavailable,
    BookingError,
    InvalidResourceSelection,
    ReservationAlreadyServed,
    ReservationNotCancellable,
    ReservationNotFound,
    ReservationNotReschedulable,
    ReservationRevisionConflict,
    SubjectAuthorityRequired,
)
from request_engine.modules.booking.application.queries.find_appointment_slots import (
    FindAppointmentSlotsQuery,
)
from request_engine.modules.booking.contracts.appointment_options import (
    AppointmentOptionCodec,
    DecodedAppointmentOption,
)
from request_engine.modules.booking.contracts.appointments import (
    AppointmentSlot,
    Reservation,
    ResourceChoice,
)
from request_engine.modules.booking.contracts.consented_changes import (
    ConsentedChange,
    ConsentedChangeBookingPort,
    ConsentedChangeRejected,
    ConsentTarget,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction

_REJECTION_CODES: tuple[tuple[type[BookingError], str], ...] = (
    (ReservationRevisionConflict, "reservation_changed"),
    (ReservationNotFound, "reservation_not_found"),
    (ReservationNotCancellable, "reservation_not_changeable"),
    (ReservationNotReschedulable, "reservation_not_changeable"),
    (ReservationAlreadyServed, "reservation_already_served"),
    (AppointmentOptionStale, "appointment_option_unavailable"),
    (AppointmentUnavailable, "appointment_option_unavailable"),
    (InvalidResourceSelection, "appointment_option_unavailable"),
    (SubjectAuthorityRequired, "holder_authority_unavailable"),
)
_TARGET_SELECT = """
    SELECT r.id, r.subject_party_id, r.status, r.revision, lower(r.during) AS start_at,
           r.offering_version_id, r.location_id, o.offering_key,
           o.display_name AS offering_display_name, l.timezone
    FROM request_engine.reservations r
    JOIN request_engine.offering_versions ov
      ON ov.organization_id = r.organization_id AND ov.id = r.offering_version_id
    JOIN request_engine.offerings o
      ON o.organization_id = ov.organization_id AND o.id = ov.offering_id
    LEFT JOIN request_engine.locations l
      ON l.organization_id = r.organization_id AND l.id = r.location_id
    WHERE r.organization_id = :organization_id
"""


class PostgresConsentedChangeBookingPort(ConsentedChangeBookingPort):
    def __init__(self, session_factory: SessionFactory, option_codec: AppointmentOptionCodec):
        self._session_factory = session_factory
        self._option_codec = option_codec
        self._reservations = CapacitySafeReservationCommands(session_factory)
        self._commitments = CapacitySafeBookingCommitmentCommands(session_factory)
        self._availability = PostgresAppointmentAvailabilityReader(session_factory)

    async def read_consent_target(
        self, organization_id: UUID, reservation_id: UUID
    ) -> ConsentTarget | None:
        row = await self._target_row(organization_id, reservation_id)
        return _target(row) if row is not None else None

    async def find_holder_targets(
        self,
        organization_id: UUID,
        holder_party_id: UUID,
        local_date: date,
        offering_key: str | None,
    ) -> tuple[ConsentTarget, ...]:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            _TARGET_SELECT
                            + """
                              AND r.subject_party_id = :holder_party_id
                              AND r.status = 'confirmed'
                              AND lower(r.during) > clock_timestamp()
                              AND (lower(r.during) AT TIME ZONE l.timezone)::date = :local_date
                              AND (CAST(:offering_key AS text) IS NULL
                                   OR o.offering_key = CAST(:offering_key AS text))
                            ORDER BY lower(r.during), r.id
                            LIMIT 5
                            """
                        ),
                        {
                            "organization_id": organization_id,
                            "holder_party_id": holder_party_id,
                            "local_date": local_date,
                            "offering_key": offering_key,
                        },
                    )
                )
                .mappings()
                .all()
            )
        return tuple(_target(row) for row in rows)

    def prepare_reschedule_parameters(
        self, organization_id: UUID, option_id: str
    ) -> tuple[dict[str, object], datetime]:
        try:
            option = self._option_codec.decode(organization_id, option_id)
        except (AppointmentOptionInvalid, AppointmentOptionExpired) as exc:
            raise ConsentedChangeRejected("appointment_option_invalid", str(exc)) from None
        return _option_parameters(option), option.start_at

    async def execute_consented_change(self, change: ConsentedChange) -> Reservation:
        try:
            if change.action == "cancel":
                return await cancel_reservation(
                    self._reservations,
                    CancelReservationCommand(
                        organization_id=change.organization_id,
                        principal_id=change.principal_id,
                        reservation_id=change.reservation_id,
                        idempotency_key=change.idempotency_key,
                        expected_revision=change.expected_revision,
                        reason=change.reason,
                        inbound_contact=change.holder_contact,
                    ),
                )
            if change.action == "reschedule":
                if "desired_local_date" in change.parameters:
                    change = await self._resolve_desired(change)
                return await reschedule_reservation(self._commitments, _reschedule_command(change))
        except BookingError as exc:
            raise ConsentedChangeRejected(_rejection_code(exc), str(exc)) from None
        raise ConsentedChangeRejected("unsupported_action", f"unsupported action {change.action}")

    async def _target_row(self, organization_id: UUID, reservation_id: UUID) -> RowMapping | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            return (
                (
                    await session.execute(
                        text(_TARGET_SELECT + " AND r.id = :reservation_id"),
                        {"organization_id": organization_id, "reservation_id": reservation_id},
                    )
                )
                .mappings()
                .first()
            )

    async def _resolve_desired(self, change: ConsentedChange) -> ConsentedChange:
        """Find the same offering at the accepted local time, at accept time (E3)."""

        row = await self._target_row(change.organization_id, change.reservation_id)
        if row is None or row["location_id"] is None or row["timezone"] is None:
            raise ConsentedChangeRejected("reservation_not_found", "Reservation not found")
        local = datetime.combine(
            date.fromisoformat(cast(str, change.parameters["desired_local_date"])),
            time.fromisoformat(cast(str, change.parameters["desired_local_time"])),
            tzinfo=ZoneInfo(cast(str, row["timezone"])),
        )
        desired = local.astimezone(UTC)
        slots = await self._availability.find_slots(
            FindAppointmentSlotsQuery(
                organization_id=change.organization_id,
                offering_version_id=cast(UUID, row["offering_version_id"]),
                window_start=desired,
                window_end=desired + timedelta(days=1),
                location_id=cast(UUID, row["location_id"]),
                limit=1,
            )
        )
        if not slots or slots[0].start_at != desired:
            raise ConsentedChangeRejected(
                "appointment_option_unavailable", "the desired time is not available"
            )
        return replace(change, parameters=_option_parameters(slots[0]))


def _target(row: RowMapping) -> ConsentTarget:
    return ConsentTarget(
        reservation_id=cast(UUID, row["id"]),
        subject_party_id=cast(UUID, row["subject_party_id"]),
        status=cast(str, row["status"]),
        revision=int(row["revision"]),
        start_at=cast(datetime, row["start_at"]),
        offering_key=cast(str, row["offering_key"]),
        offering_display_name=cast(str, row["offering_display_name"]),
        location_timezone=cast(str | None, row["timezone"]),
    )


def _option_parameters(option: DecodedAppointmentOption | AppointmentSlot) -> dict[str, object]:
    return {
        "start_at": option.start_at.isoformat(),
        "location_id": str(option.location_id),
        "planned_duration_minutes": option.planned_duration_minutes,
        "amount": str(option.amount),
        "currency": option.currency,
        "location_operational_revision": option.location_operational_revision,
        "configuration_fingerprint": option.configuration_fingerprint,
        "resources": [
            {
                "requirement_id": str(choice.requirement_id),
                "resource_id": str(choice.resource_id),
                "resource_location_assignment_id": _optional_str(
                    choice.resource_location_assignment_id
                ),
                "assignment_revision": choice.assignment_revision,
                "availability_revision": choice.availability_revision,
            }
            for choice in option.resources
        ],
    }


def _reschedule_command(change: ConsentedChange) -> RescheduleReservationCommand:
    parameters = change.parameters
    resources = cast(list[dict[str, object]], parameters["resources"])
    return RescheduleReservationCommand(
        organization_id=change.organization_id,
        principal_id=change.principal_id,
        reservation_id=change.reservation_id,
        start_at=datetime.fromisoformat(cast(str, parameters["start_at"])),
        resources=tuple(
            ResourceChoice(
                requirement_id=UUID(cast(str, item["requirement_id"])),
                resource_id=UUID(cast(str, item["resource_id"])),
                resource_location_assignment_id=_optional_uuid(
                    item["resource_location_assignment_id"]
                ),
                assignment_revision=cast(int | None, item["assignment_revision"]),
                availability_revision=cast(int | None, item["availability_revision"]),
            )
            for item in resources
        ),
        idempotency_key=change.idempotency_key,
        expected_revision=change.expected_revision,
        location_id=UUID(cast(str, parameters["location_id"])),
        expected_planned_duration_minutes=cast(int, parameters["planned_duration_minutes"]),
        expected_amount=Decimal(cast(str, parameters["amount"])),
        expected_currency=cast(str, parameters["currency"]),
        expected_location_operational_revision=cast(
            int, parameters["location_operational_revision"]
        ),
        expected_configuration_fingerprint=cast(str, parameters["configuration_fingerprint"]),
        inbound_contact=change.holder_contact,
    )


def _rejection_code(exc: BookingError) -> str:
    for error_type, code in _REJECTION_CODES:
        if isinstance(exc, error_type):
            return code
    return "booking_rejected"


def _optional_str(value: UUID | None) -> str | None:
    return str(value) if value is not None else None


def _optional_uuid(value: object) -> UUID | None:
    return UUID(cast(str, value)) if value is not None else None
