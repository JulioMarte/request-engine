from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status

from request_engine.modules.booking.api.appointment_note_routes import add_appointment_note_routes
from request_engine.modules.booking.api.arrival_estimate_routes import add_arrival_estimate_routes
from request_engine.modules.booking.api.closure_offer_routes import add_closure_offer_routes
from request_engine.modules.booking.api.dependencies import IdempotencyKey
from request_engine.modules.booking.api.discovery_booking import book_selected_option
from request_engine.modules.booking.api.holder_reservation_routes import (
    add_holder_reservation_routes,
)
from request_engine.modules.booking.api.models import (
    AppointmentSlotView,
    AttendanceResponseBody,
    AttendanceStateView,
    BookAppointmentBody,
    CancelReservationBody,
    RescheduleReservationBody,
    ReservationReadView,
    ReservationView,
)
from request_engine.modules.booking.api.slot_filter_params import (
    LOCAL_TIME_PATTERN as _LOCAL_TIME_PATTERN,
)
from request_engine.modules.booking.api.slot_filter_params import slot_start_filter
from request_engine.modules.booking.api.subject_change_routes import add_subject_change_routes
from request_engine.modules.booking.api.visit_kind_change_routes import (
    add_visit_kind_change_routes,
)
from request_engine.modules.booking.application import errors as booking_errors
from request_engine.modules.booking.application.authority import SUBJECT_OVERRIDE_PERMISSION
from request_engine.modules.booking.application.closure_offers import (
    ClosureOfferCommands,
    ClosureOfferReader,
)
from request_engine.modules.booking.application.commands.add_appointment_note import (
    AddAppointmentNoteHandler,
)
from request_engine.modules.booking.application.commands.book_appointment import (
    BookAppointmentHandler,
)
from request_engine.modules.booking.application.commands.cancel_reservation import (
    CancelReservationCommand,
    CancelReservationHandler,
    cancel_reservation,
)
from request_engine.modules.booking.application.commands.change_reservation_subject import (
    ChangeReservationSubjectHandler,
)
from request_engine.modules.booking.application.commands.change_reservation_visit_kind import (
    ChangeReservationVisitKindHandler,
)
from request_engine.modules.booking.application.commands.record_arrival_estimate import (
    RecordArrivalEstimateHandler,
)
from request_engine.modules.booking.application.commands.record_attendance import (
    RecordAttendanceResponseCommand,
    RecordAttendanceResponseHandler,
    record_attendance_response,
)
from request_engine.modules.booking.application.commands.reschedule_reservation import (
    RescheduleReservationCommand,
    RescheduleReservationHandler,
    reschedule_reservation,
)
from request_engine.modules.booking.application.queries import find_appointment_slots
from request_engine.modules.booking.application.queries.get_reservation_status import (
    ReservationReader,
    get_reservation_status,
)
from request_engine.modules.booking.application.queries.holder_reservations import (
    HolderReservationReader,
)
from request_engine.modules.booking.application.queries.list_appointment_notes import (
    NOTES_READ_CAPABILITY,
    AppointmentNoteReader,
)
from request_engine.modules.booking.contracts.appointment_options import AppointmentOptionCodec
from request_engine.modules.booking.contracts.discovery import DiscoveryHandoffReader
from request_engine.modules.tenancy.contracts.authority import PartyAuthorityReader
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    admit_inbound_contact,
)


def create_router(
    *,
    availability_reader: find_appointment_slots.AppointmentAvailabilityReader,
    option_codec: AppointmentOptionCodec,
    discovery_handoff_reader: DiscoveryHandoffReader,
    book_handler: BookAppointmentHandler,
    cancel_handler: CancelReservationHandler,
    reschedule_handler: RescheduleReservationHandler,
    attendance_handler: RecordAttendanceResponseHandler,
    arrival_estimate_handler: RecordArrivalEstimateHandler,
    note_handler: AddAppointmentNoteHandler,
    note_reader: AppointmentNoteReader,
    reservation_reader: ReservationReader,
    authority_reader: PartyAuthorityReader,
    actor_resolver: ActorResolver,
    holder_reader: HolderReservationReader | None = None,
    subject_change_handler: ChangeReservationSubjectHandler | None = None,
    visit_kind_change_handler: ChangeReservationVisitKindHandler | None = None,
    closure_offer_commands: ClosureOfferCommands | None = None,
    closure_offer_reader: ClosureOfferReader | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/v1/appointments", tags=["appointments"])

    async def authenticated_actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def slots(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        offering_version_id: UUID,
        window_start: datetime,
        window_end: datetime,
        location_id: UUID | None = None,
        resource_id: UUID | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        weekdays: Annotated[
            list[str] | None,
            Query(
                description=(
                    "Only slots starting on these ISO weekdays (1 = Monday .. 7 = Sunday) in "
                    "the slot's location timezone; repeat the parameter or separate by commas."
                ),
            ),
        ] = None,
        local_time_from: Annotated[
            str | None,
            Query(
                pattern=_LOCAL_TIME_PATTERN,
                description="Only slots starting at or after this local HH:MM (inclusive).",
            ),
        ] = None,
        local_time_to: Annotated[
            str | None,
            Query(
                pattern=_LOCAL_TIME_PATTERN,
                description="Only slots starting before this local HH:MM (exclusive).",
            ),
        ] = None,
    ) -> tuple[AppointmentSlotView, ...]:
        require_capability(actor, "appointments.find_slots")
        start_filter = slot_start_filter(weekdays, local_time_from, local_time_to)
        result = await find_appointment_slots.find_appointment_slots(
            availability_reader,
            find_appointment_slots.FindAppointmentSlotsQuery(
                organization_id=actor.organization_id,
                offering_version_id=offering_version_id,
                window_start=window_start,
                window_end=window_end,
                location_id=location_id,
                resource_id=resource_id,
                limit=limit,
                start_filter=start_filter,
            ),
        )
        return tuple(
            AppointmentSlotView.from_contract(
                item,
                option_id=option_codec.issue(actor.organization_id, item),
            )
            for item in result
        )

    async def book(
        body: BookAppointmentBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> ReservationView:
        require_capability(actor, "appointments.book")
        reservation = await book_selected_option(
            body=body,
            actor=actor,
            inbound_contact=admit_inbound_contact(inbound_contact, actor),
            idempotency_key=idempotency_key,
            option_codec=option_codec,
            handoff_reader=discovery_handoff_reader,
            handler=book_handler,
        )
        return ReservationView.from_contract(reservation)

    async def reservation_status(
        reservation_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        inbound_contact: InboundContactHeader = None,
    ) -> ReservationReadView:
        require_capability(actor, "appointments.read")
        sender = admit_inbound_contact(inbound_contact, actor)
        reservation = await get_reservation_status(
            reservation_reader,
            authority_reader,
            organization_id=actor.organization_id,
            principal_id=actor.principal_id,
            reservation_id=reservation_id,
            allow_subject_override=actor.allows(SUBJECT_OVERRIDE_PERMISSION),
            sender=sender,
            holder_reader=holder_reader,
        )
        if reservation is None:
            raise booking_errors.ReservationNotFound(reservation_id)
        notes = (
            await note_reader.summarize(actor.organization_id, reservation_id)
            if actor.allows(NOTES_READ_CAPABILITY)
            else None
        )
        return ReservationReadView.from_read(reservation, notes)

    async def cancel(
        reservation_id: UUID,
        body: CancelReservationBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> ReservationView:
        require_capability(actor, "appointments.cancel")
        attested_contact = admit_inbound_contact(inbound_contact, actor)
        reservation = await cancel_reservation(
            cancel_handler,
            CancelReservationCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                reservation_id=reservation_id,
                reason=body.reason,
                idempotency_key=idempotency_key,
                expected_revision=body.expected_revision,
                allow_subject_override=actor.allows(SUBJECT_OVERRIDE_PERMISSION),
                inbound_contact=attested_contact,
                patient_reason=body.patient_reason,
            ),
        )
        return ReservationView.from_contract(reservation)

    async def reschedule(
        reservation_id: UUID,
        body: RescheduleReservationBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> ReservationView:
        require_capability(actor, "appointments.reschedule")
        attested_contact = admit_inbound_contact(inbound_contact, actor)
        option = option_codec.decode(actor.organization_id, body.option_id)
        reservation = await reschedule_reservation(
            reschedule_handler,
            RescheduleReservationCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                reservation_id=reservation_id,
                start_at=option.start_at,
                resources=option.resources,
                location_id=option.location_id,
                expected_planned_duration_minutes=option.planned_duration_minutes,
                expected_amount=option.amount,
                expected_currency=option.currency,
                expected_location_operational_revision=option.location_operational_revision,
                expected_configuration_fingerprint=option.configuration_fingerprint,
                idempotency_key=idempotency_key,
                expected_revision=body.expected_revision,
                allow_subject_override=actor.allows(SUBJECT_OVERRIDE_PERMISSION),
                inbound_contact=attested_contact,
                patient_reason=body.patient_reason,
            ),
        )
        return ReservationView.from_contract(reservation)

    async def attendance_response(
        reservation_id: UUID,
        body: AttendanceResponseBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> AttendanceStateView:
        require_capability(actor, "appointments.confirm_attendance")
        sender = admit_inbound_contact(inbound_contact, actor)
        attendance = await record_attendance_response(
            attendance_handler,
            RecordAttendanceResponseCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                reservation_id=reservation_id,
                response=body.response,
                source_key="http",
                idempotency_key=idempotency_key,
                expected_revision=body.expected_revision,
                allow_subject_override=actor.allows(SUBJECT_OVERRIDE_PERMISSION),
                inbound_contact=sender,
            ),
        )
        return AttendanceStateView.from_contract(attendance)

    add_capability_route(
        router,
        "/slots",
        slots,
        capability="appointments.find_slots",
        methods=["GET"],
        operation_id="appointments_find_slots",
        tool_name="appointments_find_slots",
        tool_audiences=("operator",),
        summary="Find appointment slots",
        description=(
            "Find bookable appointment options for an offering version in a time window, "
            "earliest first. Optional weekdays and local_time_from/local_time_to filter slot "
            "starts in the location timezone before the limit is applied. Each returned "
            "option_id is a signed, short-lived token used to book or reschedule."
        ),
        response_model=tuple[AppointmentSlotView, ...],
        response_model_exclude_none=True,
    )
    add_capability_route(
        router,
        "",
        book,
        capability="appointments.book",
        methods=["POST"],
        operation_id="appointments_book",
        tool_name="appointments_book",
        tool_audiences=("operator",),
        summary="Book an appointment",
        description=(
            "Book an appointment for a registered Party using an option_id returned by "
            "appointments_find_slots."
        ),
        response_model=ReservationView,
        status_code=status.HTTP_201_CREATED,
    )
    # Registered before "/{reservation_id}" so "closure-offers" is never parsed as an id.
    if closure_offer_commands is not None and closure_offer_reader is not None:
        add_closure_offer_routes(
            router,
            commands=closure_offer_commands,
            reader=closure_offer_reader,
            authenticated_actor=authenticated_actor,
        )
    # Registered before "/{reservation_id}" so "mine" is never parsed as an id.
    if holder_reader is not None:
        add_holder_reservation_routes(
            router, reader=holder_reader, authenticated_actor=authenticated_actor
        )
    add_capability_route(
        router,
        "/{reservation_id}",
        reservation_status,
        capability="appointments.read",
        methods=["GET"],
        operation_id="appointments_read",
        tool_name="appointments_read",
        tool_audiences=("operator",),
        summary="Read an appointment",
        description=(
            "Read the current state and revision of one appointment reservation. Staff "
            "callers holding appointments.day_board also get note_count and latest_note."
        ),
        response_model=ReservationReadView,
    )
    add_capability_route(
        router,
        "/{reservation_id}/cancel",
        cancel,
        capability="appointments.cancel",
        methods=["POST"],
        operation_id="appointments_cancel",
        tool_name="appointments_cancel",
        tool_audiences=("operator",),
        summary="Cancel an appointment",
        description=(
            "Cancel an appointment reservation. Requires the reservation's current revision "
            "from appointments_read."
        ),
        response_model=ReservationView,
    )
    add_capability_route(
        router,
        "/{reservation_id}/reschedule",
        reschedule,
        capability="appointments.reschedule",
        methods=["POST"],
        operation_id="appointments_reschedule",
        tool_name="appointments_reschedule",
        tool_audiences=("operator",),
        summary="Reschedule an appointment",
        description=(
            "Move an appointment to a new option_id from appointments_find_slots. Requires "
            "the reservation's current revision from appointments_read."
        ),
        response_model=ReservationView,
    )
    add_capability_route(
        router,
        "/{reservation_id}/attendance",
        attendance_response,
        capability="appointments.confirm_attendance",
        methods=["POST"],
        operation_id="appointments_confirm_attendance",
        summary="Record the holder's answer to an attendance confirmation request",
        description=(
            "accepted or declined, with expected_revision = the Reservation revision "
            "(appointments_read). With X-RE-Inbound-Contact the holder's own authority "
            "applies (holder, client-to-client Representation or booked-by)."
        ),
        response_model=AttendanceStateView,
    )
    if subject_change_handler is not None:
        add_subject_change_routes(
            router, handler=subject_change_handler, authenticated_actor=authenticated_actor
        )
    if visit_kind_change_handler is not None:
        add_visit_kind_change_routes(
            router, handler=visit_kind_change_handler, authenticated_actor=authenticated_actor
        )
    add_arrival_estimate_routes(router, arrival_estimate_handler, actor_resolver)
    add_appointment_note_routes(router, note_handler, note_reader, actor_resolver)
    return router
