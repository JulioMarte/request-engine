from dataclasses import asdict
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, status
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.catalog.api.bootstrap_models import (
    OfferingBootstrapView,
    ResourceCapabilityView,
)
from request_engine.modules.catalog.application.commands import (
    set_offering_version_booking_policy as policy_commands,
)
from request_engine.modules.catalog.application.commands.bootstrap_catalog import (
    DEFAULT_RESERVATION_POLICY,
    CatalogBootstrapHandler,
    ChannelPolicyInput,
    CreateOfferingCommand,
    CreateResourceCapabilityCommand,
    OfferingRequirementInput,
    ReservationPolicyInput,
    create_offering,
    create_resource_capability,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability

IdempotencyKey = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, max_length=250),
]


class ResourceCapabilityBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authority_party_id: UUID
    capability_key: str = Field(min_length=1, max_length=160)
    display_name: str = Field(min_length=1, max_length=200)


class OfferingRequirementBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    capability_id: UUID
    quantity: int = Field(default=1, ge=1)


class ChannelPolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channels: tuple[Literal["email", "phone", "sms", "voice", "whatsapp"], ...]
    provider_key: str | None = Field(default=None, min_length=1, max_length=128)
    reconcile_after_seconds: int = Field(default=300, ge=30, le=86400)
    retry_after_seconds: int = Field(default=60, ge=30, le=86400)


class ReservationPolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation: bool = False
    reminders_before_minutes: tuple[int, ...] = ()
    channel_policy: ChannelPolicyBody | None = None
    attendance_confirmation_required: bool = False
    attendance_request_before_minutes: int | None = Field(default=None, gt=0)
    decline_action: Literal["keep", "cancel"] = "keep"
    no_show_after_minutes: int | None = Field(default=None, gt=0)
    slot_recovery_enabled: bool = False
    slot_recovery_minimum_lead_minutes: int = Field(default=30, gt=0)


class OfferingBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authority_party_id: UUID
    offering_key: str = Field(min_length=1, max_length=160)
    display_name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    duration_minutes: int | None = Field(
        default=None,
        gt=0,
        le=1440,
        description=(
            "Required when bookable is true. A non-bookable product may omit it; "
            "without a duration it must be requestable."
        ),
    )
    bookable: bool = True
    requestable: bool = True
    slot_step_minutes: int = Field(default=30, gt=0, le=1440)
    requirements: tuple[OfferingRequirementBody, ...] = ()
    reservation_policy: ReservationPolicyBody | None = Field(
        default=None,
        description=(
            "Initial booking policy. Omitted or null on a bookable offering: the "
            "«Equilibrado» default (booking "
            "confirmation, no separate reminder, attendance request 1440 minutes before, "
            "channels whatsapp then email, decline keeps the appointment). An explicit "
            "object, even with everything off, is stored as sent."
        ),
    )
    unit_label: str | None = Field(
        default=None,
        min_length=1,
        max_length=40,
        description="Sale unit for per-unit priced products, e.g. 'galón' or 'caja de 100'.",
    )


class BookingAttendancePolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_required: bool = False
    attendance_request_before_minutes: int | None = Field(default=None, gt=0)
    decline_action: Literal["keep", "cancel"] = "keep"
    no_response_action: Literal["keep"] = "keep"
    no_show_after_minutes: int | None = Field(default=None, gt=0)


class BookingCommunicationsPolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation: bool = False
    reminders_before_minutes: tuple[int, ...] = ()
    channel_policy: ChannelPolicyBody | None = None
    follow_up_after_days: int | None = Field(
        default=None,
        ge=1,
        le=3660,
        description=(
            "Follow-up recall: days after an attended visit (check-in or completed "
            "service) when the engine schedules a follow_up_due notice to the patient. "
            "Null turns the recall off. Skipped when the patient already has a later "
            "appointment of the same service; a new booking of it cancels a pending recall."
        ),
    )


class BookingSlotRecoveryPolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    minimum_lead_minutes: int = Field(default=30, gt=0)


class BookingPolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slot_step_minutes: int = Field(default=30, gt=0, le=1440)
    attendance: BookingAttendancePolicyBody = BookingAttendancePolicyBody()
    communications: BookingCommunicationsPolicyBody = BookingCommunicationsPolicyBody()
    slot_recovery: BookingSlotRecoveryPolicyBody = BookingSlotRecoveryPolicyBody()
    attendance_mode: Literal["appointment", "arrival", "both"] = Field(
        default="appointment",
        description=(
            "How the service is attended: appointment (times are offered and booked), "
            "arrival (by arrival order in the service queue linked to the offering; "
            "appointments_find_slots and every timed booking answer 409 "
            "offering_is_arrival_only) or both."
        ),
    )


class SetBookingPolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authority_party_id: UUID
    expected_revision: int = Field(ge=0)
    booking_policy: BookingPolicyBody


class OfferingVersionBookingPolicyView(BaseModel):
    offering_version_id: UUID
    booking_policy_revision: int
    policy: BookingPolicyBody


def _policy_input(policy: BookingPolicyBody) -> policy_commands.BookingPolicyInput:
    channels = policy.communications.channel_policy
    channel_policy = (
        ChannelPolicyInput(
            channels=channels.channels,
            provider_key=channels.provider_key,
            reconcile_after_seconds=channels.reconcile_after_seconds,
            retry_after_seconds=channels.retry_after_seconds,
        )
        if channels is not None
        else None
    )
    return policy_commands.BookingPolicyInput(
        attendance_mode=policy.attendance_mode,
        slot_step_minutes=policy.slot_step_minutes,
        attendance=policy_commands.BookingAttendancePolicyInput(
            confirmation_required=policy.attendance.confirmation_required,
            attendance_request_before_minutes=(policy.attendance.attendance_request_before_minutes),
            decline_action=policy.attendance.decline_action,
            no_response_action=policy.attendance.no_response_action,
            no_show_after_minutes=policy.attendance.no_show_after_minutes,
        ),
        communications=policy_commands.BookingCommunicationsPolicyInput(
            confirmation=policy.communications.confirmation,
            reminders_before_minutes=policy.communications.reminders_before_minutes,
            channel_policy=channel_policy,
            follow_up_after_days=policy.communications.follow_up_after_days,
        ),
        slot_recovery=policy_commands.BookingSlotRecoveryPolicyInput(
            enabled=policy.slot_recovery.enabled,
            minimum_lead_minutes=policy.slot_recovery.minimum_lead_minutes,
        ),
    )


def _reservation_policy_input(
    policy: ReservationPolicyBody | None, *, bookable: bool
) -> ReservationPolicyInput:
    """The caller's policy as sent; none at all means the «Equilibrado» default for a
    bookable service (a product that is never booked keeps every message off)."""

    if policy is None:
        return DEFAULT_RESERVATION_POLICY if bookable else ReservationPolicyInput()
    channels = policy.channel_policy
    return ReservationPolicyInput(
        confirmation=policy.confirmation,
        reminders_before_minutes=policy.reminders_before_minutes,
        channel_policy=(
            ChannelPolicyInput(
                channels=channels.channels,
                provider_key=channels.provider_key,
                reconcile_after_seconds=channels.reconcile_after_seconds,
                retry_after_seconds=channels.retry_after_seconds,
            )
            if channels is not None
            else None
        ),
        attendance_confirmation_required=policy.attendance_confirmation_required,
        attendance_request_before_minutes=policy.attendance_request_before_minutes,
        decline_action=policy.decline_action,
        no_show_after_minutes=policy.no_show_after_minutes,
        slot_recovery_enabled=policy.slot_recovery_enabled,
        slot_recovery_minimum_lead_minutes=policy.slot_recovery_minimum_lead_minutes,
    )


def create_bootstrap_router(
    *,
    handler: CatalogBootstrapHandler,
    policy_handler: policy_commands.SetOfferingVersionBookingPolicyHandler,
    actor_resolver: ActorResolver,
) -> APIRouter:
    router = APIRouter(prefix="/v1/catalog", tags=["catalog"])

    async def actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def capability(
        body: ResourceCapabilityBody,
        idempotency_key: IdempotencyKey,
        current: Annotated[ActorContext, Depends(actor)],
    ) -> ResourceCapabilityView:
        require_capability(current, "catalog.manage")
        result = await create_resource_capability(
            handler,
            CreateResourceCapabilityCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                authority_party_id=body.authority_party_id,
                capability_key=body.capability_key,
                display_name=body.display_name,
                idempotency_key=idempotency_key,
            ),
        )
        return ResourceCapabilityView.model_validate(result)

    async def offering(
        body: OfferingBody,
        idempotency_key: IdempotencyKey,
        current: Annotated[ActorContext, Depends(actor)],
    ) -> OfferingBootstrapView:
        require_capability(current, "catalog.manage")
        result = await create_offering(
            handler,
            CreateOfferingCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                authority_party_id=body.authority_party_id,
                offering_key=body.offering_key,
                display_name=body.display_name,
                description=body.description,
                duration_minutes=body.duration_minutes,
                bookable=body.bookable,
                requestable=body.requestable,
                slot_step_minutes=body.slot_step_minutes,
                requirements=tuple(
                    OfferingRequirementInput(item.capability_id, item.quantity)
                    for item in body.requirements
                ),
                reservation_policy=_reservation_policy_input(
                    body.reservation_policy, bookable=body.bookable
                ),
                idempotency_key=idempotency_key,
                unit_label=body.unit_label,
            ),
        )
        return OfferingBootstrapView.model_validate(result)

    async def booking_policy(
        offering_version_id: UUID,
        body: SetBookingPolicyBody,
        idempotency_key: IdempotencyKey,
        current: Annotated[ActorContext, Depends(actor)],
    ) -> OfferingVersionBookingPolicyView:
        """Append a policy override for future reservations, preserving existing snapshots.

        Read exact version configuration first; bootstrap policy uses revision 0.
        Current catalog.manage and exact operations.manage_terms Party authority
        are checked inside the owner transaction before every idempotency lookup.
        Retry an uncertain result with the same key/body; withdrawn authority
        denies even completed-result replay. Admission before withdrawal may finish.
        """
        require_capability(current, "catalog.manage")
        result = await policy_commands.set_offering_version_booking_policy(
            policy_handler,
            policy_commands.SetOfferingVersionBookingPolicyCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                authority_party_id=body.authority_party_id,
                offering_version_id=offering_version_id,
                expected_revision=body.expected_revision,
                policy=_policy_input(body.booking_policy),
                idempotency_key=idempotency_key,
            ),
        )
        return OfferingVersionBookingPolicyView(
            offering_version_id=result.offering_version_id,
            booking_policy_revision=result.booking_policy_revision,
            policy=BookingPolicyBody.model_validate(asdict(result.policy)),
        )

    add_capability_route(
        router,
        "/resource-capabilities",
        capability,
        capability="catalog.manage",
        methods=["POST"],
        operation_id="catalog_manage_resource_capabilities",
        response_model=ResourceCapabilityView,
        status_code=status.HTTP_201_CREATED,
    )
    add_capability_route(
        router,
        "/offerings",
        offering,
        capability="catalog.manage",
        methods=["POST"],
        operation_id="catalog_manage_offerings",
        response_model=OfferingBootstrapView,
        status_code=status.HTTP_201_CREATED,
    )
    add_capability_route(
        router,
        "/offerings/{offering_version_id}/booking-policy",
        booking_policy,
        capability="catalog.manage",
        methods=["PUT"],
        operation_id="catalog_manage_offering_version_booking_policy",
        response_model=OfferingVersionBookingPolicyView,
    )
    return router
