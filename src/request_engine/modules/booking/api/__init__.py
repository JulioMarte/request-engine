from fastapi import FastAPI

from request_engine.modules.booking.adapters.appointment_options import SignedAppointmentOptionCodec
from request_engine.modules.booking.adapters.db import attendance_commands
from request_engine.modules.booking.adapters.db.appointment_availability_reader import (
    PostgresAppointmentAvailabilityReader,
)
from request_engine.modules.booking.adapters.db.appointment_note_commands import (
    PostgresAppointmentNoteCommands,
)
from request_engine.modules.booking.adapters.db.appointment_note_reader import (
    PostgresAppointmentNoteReader,
)
from request_engine.modules.booking.adapters.db.arrival_estimate_commands import (
    PostgresArrivalEstimateCommands,
)
from request_engine.modules.booking.adapters.db.capacity_error_boundary import (
    CapacitySafeBookingCommitmentCommands,
    CapacitySafeReservationCommands,
)
from request_engine.modules.booking.adapters.db.closure_offer_commands import (
    PostgresClosureOfferCommands,
)
from request_engine.modules.booking.adapters.db.closure_offer_reader import (
    PostgresClosureOfferReader,
)
from request_engine.modules.booking.adapters.db.consented_change_port import (
    PostgresConsentedChangeBookingPort,
)
from request_engine.modules.booking.adapters.db.contextual_config_commands import (
    PostgresContextualConfigCommands,
)
from request_engine.modules.booking.adapters.db.contextual_supply_lifecycle_commands import (
    PostgresContextualSupplyLifecycleCommands,
)
from request_engine.modules.booking.adapters.db.contextual_terms_supersession_commands import (
    PostgresContextualTermsSupersessionCommands,
)
from request_engine.modules.booking.adapters.db.holder_reservation_reader import (
    PostgresHolderReservationReader,
)
from request_engine.modules.booking.adapters.db.reservation_reader import PostgresReservationReader
from request_engine.modules.booking.adapters.db.resource_creation_commands import (
    PostgresResourceCreationCommands,
)
from request_engine.modules.booking.adapters.db.resource_schedule_exception_commands import (
    PostgresResourceScheduleExceptionCommands,
)
from request_engine.modules.booking.adapters.db.subject_change_commands import (
    PostgresReservationSubjectCommands,
)
from request_engine.modules.booking.adapters.db.supply_configuration_reader import (
    PostgresSupplyConfigurationReader,
)
from request_engine.modules.booking.adapters.db.visit_kind_change_commands import (
    PostgresReservationVisitKindCommands,
)
from request_engine.modules.booking.adapters.discovery_error_boundary import (
    DiscoverySafeBookAppointmentHandler,
)
from request_engine.modules.booking.adapters.discovery_handoff_reader import (
    PostgresDiscoveryHandoffReader,
)
from request_engine.modules.booking.api.day_board_install import install_day_board_http
from request_engine.modules.booking.api.errors import booking_error_handler
from request_engine.modules.booking.api.operational_assignment_router import (
    create_operational_assignment_router,
)
from request_engine.modules.booking.api.operational_errors import (
    booking_operational_error_handler,
    register_terms_input_error_handler,
)
from request_engine.modules.booking.api.operational_exception_router import (
    create_operational_exception_router,
)
from request_engine.modules.booking.api.operational_terms_router import (
    create_operational_terms_router,
)
from request_engine.modules.booking.api.resource_bootstrap_router import (
    create_resource_bootstrap_router,
)
from request_engine.modules.booking.api.resource_configuration_install import (
    install_resource_configuration_http,
)
from request_engine.modules.booking.api.router import create_router
from request_engine.modules.booking.api.supply_configuration_router import (
    create_supply_configuration_router,
)
from request_engine.modules.booking.application.errors import BookingError
from request_engine.modules.booking.application.operational_errors import (
    ContextualConfigurationConflict,
    ResourceAvailabilityRevisionConflict,
    ResourceLocationAssignmentRevisionConflict,
)
from request_engine.modules.booking.contracts.appointment_options import AppointmentOptionCodec
from request_engine.modules.booking.contracts.consented_changes import ConsentedChangeBookingPort
from request_engine.modules.tenancy.contracts.authority import PartyAuthorityReader
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.http import ActorResolver


def install_http(
    app: FastAPI,
    *,
    session_factory: SessionFactory,
    actor_resolver: ActorResolver,
    party_authority_reader: PartyAuthorityReader,
    appointment_option_signing_key: bytes | None = None,
    appointment_option_codec: AppointmentOptionCodec | None = None,
) -> ConsentedChangeBookingPort:
    """Install Booking HTTP and return the holder-consented change port.

    The port shares the option codec used by the HTTP surface, so a consent
    request verifies the very same option tokens the slot search issues.
    """
    if appointment_option_codec is not None and appointment_option_signing_key is not None:
        raise ValueError("provide appointment option codec or signing key, not both")
    option_codec = appointment_option_codec
    if option_codec is None:
        if appointment_option_signing_key is None:
            raise ValueError("appointment option signing requires a codec or signing key")
        option_codec = SignedAppointmentOptionCodec(appointment_option_signing_key)
    reservations = CapacitySafeReservationCommands(session_factory)
    commitments = CapacitySafeBookingCommitmentCommands(session_factory)
    app.add_exception_handler(BookingError, booking_error_handler)
    install_day_board_http(app, session_factory=session_factory, actor_resolver=actor_resolver)
    app.include_router(
        create_supply_configuration_router(
            reader=PostgresSupplyConfigurationReader(session_factory),
            actor_resolver=actor_resolver,
        )
    )
    app.include_router(
        create_router(
            availability_reader=PostgresAppointmentAvailabilityReader(session_factory),
            option_codec=option_codec,
            discovery_handoff_reader=PostgresDiscoveryHandoffReader(session_factory),
            book_handler=DiscoverySafeBookAppointmentHandler(reservations),
            cancel_handler=reservations,
            reschedule_handler=commitments,
            attendance_handler=attendance_commands.PostgresAttendanceCommands(session_factory),
            arrival_estimate_handler=PostgresArrivalEstimateCommands(session_factory),
            note_handler=PostgresAppointmentNoteCommands(session_factory),
            note_reader=PostgresAppointmentNoteReader(session_factory),
            reservation_reader=PostgresReservationReader(session_factory),
            authority_reader=party_authority_reader,
            actor_resolver=actor_resolver,
            holder_reader=PostgresHolderReservationReader(session_factory),
            subject_change_handler=PostgresReservationSubjectCommands(session_factory),
            visit_kind_change_handler=PostgresReservationVisitKindCommands(session_factory),
            closure_offer_commands=PostgresClosureOfferCommands(session_factory),
            closure_offer_reader=PostgresClosureOfferReader(session_factory),
        )
    )
    app.include_router(
        create_resource_bootstrap_router(
            handler=PostgresResourceCreationCommands(session_factory),
            actor_resolver=actor_resolver,
        )
    )
    return PostgresConsentedChangeBookingPort(session_factory, option_codec)


def install_operational_http(
    app: FastAPI,
    *,
    session_factory: SessionFactory,
    actor_resolver: ActorResolver,
) -> None:
    """Connect Booking configuration commands to the operator HTTP process."""
    register_terms_input_error_handler(app)
    for error_type in (
        ResourceAvailabilityRevisionConflict,
        ResourceLocationAssignmentRevisionConflict,
        ContextualConfigurationConflict,
    ):
        app.add_exception_handler(error_type, booking_operational_error_handler)
    config = PostgresContextualConfigCommands(session_factory)
    lifecycle = PostgresContextualSupplyLifecycleCommands(session_factory)
    app.include_router(
        create_operational_assignment_router(
            assign_handler=config,
            retire_handler=lifecycle,
            availability_handler=lifecycle,
            actor_resolver=actor_resolver,
        )
    )
    app.include_router(
        create_operational_exception_router(
            assignment_handler=lifecycle,
            resource_handler=PostgresResourceScheduleExceptionCommands(session_factory),
            actor_resolver=actor_resolver,
        )
    )
    install_resource_configuration_http(
        app, session_factory=session_factory, actor_resolver=actor_resolver
    )
    app.include_router(
        create_operational_terms_router(
            configure_handler=config,
            supersede_handler=PostgresContextualTermsSupersessionCommands(session_factory),
            actor_resolver=actor_resolver,
        )
    )
