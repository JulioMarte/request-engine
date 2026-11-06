from datetime import datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

from sqlalchemy import text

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
from request_engine.modules.booking.contracts.appointment_options import AppointmentOptionCodec
from request_engine.modules.booking.contracts.appointments import Reservation, ResourceChoice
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


class PostgresConsentedChangeBookingPort(ConsentedChangeBookingPort):
    def __init__(self, session_factory: SessionFactory, option_codec: AppointmentOptionCodec):
        self._session_factory = session_factory
        self._option_codec = option_codec
        self._reservations = CapacitySafeReservationCommands(session_factory)
        self._commitments = CapacitySafeBookingCommitmentCommands(session_factory)

    async def read_consent_target(
        self, organization_id: UUID, reservation_id: UUID
    ) -> ConsentTarget | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            row = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT id, subject_party_id, status, revision, lower(during) AS start_at
                            FROM request_engine.reservations
                            WHERE organization_id = :organization_id
                              AND id = :reservation_id
                            """
                        ),
                        {"organization_id": organization_id, "reservation_id": reservation_id},
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        return ConsentTarget(
            reservation_id=cast(UUID, row["id"]),
            subject_party_id=cast(UUID, row["subject_party_id"]),
            status=cast(str, row["status"]),
            revision=int(row["revision"]),
            start_at=cast(datetime, row["start_at"]),
        )

    def prepare_reschedule_parameters(
        self, organization_id: UUID, option_id: str
    ) -> tuple[dict[str, object], datetime]:
        try:
            option = self._option_codec.decode(organization_id, option_id)
        except (AppointmentOptionInvalid, AppointmentOptionExpired) as exc:
            raise ConsentedChangeRejected("appointment_option_invalid", str(exc)) from None
        parameters: dict[str, object] = {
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
        return parameters, option.start_at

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
                return await reschedule_reservation(self._commitments, _reschedule_command(change))
        except BookingError as exc:
            raise ConsentedChangeRejected(_rejection_code(exc), str(exc)) from None
        raise ConsentedChangeRejected("unsupported_action", f"unsupported action {change.action}")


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
