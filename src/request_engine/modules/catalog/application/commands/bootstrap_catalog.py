from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from request_engine.modules.catalog.application.errors import CatalogInvalidInput

MAX_DURATION_MINUTES = 1440


@dataclass(frozen=True, slots=True)
class CreateResourceCapabilityCommand:
    organization_id: UUID
    principal_id: UUID
    authority_party_id: UUID
    capability_key: str
    display_name: str
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class ResourceCapabilityState:
    capability_id: UUID
    capability_key: str
    display_name: str


@dataclass(frozen=True, slots=True)
class OfferingRequirementInput:
    capability_id: UUID
    quantity: int = 1


@dataclass(frozen=True, slots=True)
class ChannelPolicyInput:
    channels: tuple[Literal["email", "phone", "sms", "voice", "whatsapp"], ...]
    provider_key: str | None = None
    reconcile_after_seconds: int = 300
    retry_after_seconds: int = 60


@dataclass(frozen=True, slots=True)
class ReservationPolicyInput:
    confirmation: bool = False
    reminders_before_minutes: tuple[int, ...] = ()
    channel_policy: ChannelPolicyInput | None = None
    attendance_confirmation_required: bool = False
    attendance_request_before_minutes: int | None = None
    decline_action: Literal["keep", "cancel"] = "keep"
    no_show_after_minutes: int | None = None
    slot_recovery_enabled: bool = False
    slot_recovery_minimum_lead_minutes: int = 30


# «Equilibrado» (owner decisions 2026-11-11 and 2026-11-30): the booking policy of a new
# service when the creator sent none. Messages only, informative without bombarding: the
# booking confirmation right away, one reminder 3 days before (Kaiser RCT, n=54,066:
# reminders at 3 days and 1 day cut no-shows from 5.3 % to 4.4 %) and one attendance
# request the day before (it doubles as the day-before reminder: channels writes day,
# hour and place). A step whose instant already passed when the booking is reconciled is
# skipped, so a booking made 1-2 days ahead gets no 3-day reminder. Channels are what
# apps/channels carries today, WhatsApp first and email second; SMS is not carried yet
# (``channel_not_configured``) and calls stay off. An unanswered request changes nothing
# (``no_response_action`` is ``keep``) and a «no» keeps the appointment
# (``decline_action`` ``keep``) for staff to act on. A freed time (cancelled or moved
# appointment starting at least 2 hours later) is offered to the waitlist: the assistant
# offers the waitlist to patients by default, so a service without recovery would break
# that promise. An explicit policy, even all off, is stored as sent; existing services are
# never rewritten by this default.
DEFAULT_ATTENDANCE_REQUEST_BEFORE_MINUTES = 1440
DEFAULT_REMINDERS_BEFORE_MINUTES = (4320,)
DEFAULT_SLOT_RECOVERY_MINIMUM_LEAD_MINUTES = 120
DEFAULT_RESERVATION_POLICY = ReservationPolicyInput(
    confirmation=True,
    reminders_before_minutes=DEFAULT_REMINDERS_BEFORE_MINUTES,
    channel_policy=ChannelPolicyInput(channels=("whatsapp", "email")),
    attendance_confirmation_required=True,
    attendance_request_before_minutes=DEFAULT_ATTENDANCE_REQUEST_BEFORE_MINUTES,
    decline_action="keep",
    slot_recovery_enabled=True,
    slot_recovery_minimum_lead_minutes=DEFAULT_SLOT_RECOVERY_MINIMUM_LEAD_MINUTES,
)


@dataclass(frozen=True, slots=True)
class CreateOfferingCommand:
    organization_id: UUID
    principal_id: UUID
    authority_party_id: UUID
    offering_key: str
    display_name: str
    description: str | None
    duration_minutes: int | None
    bookable: bool
    requestable: bool
    slot_step_minutes: int
    requirements: tuple[OfferingRequirementInput, ...]
    reservation_policy: ReservationPolicyInput
    idempotency_key: str
    unit_label: str | None = None


@dataclass(frozen=True, slots=True)
class OfferingBootstrapState:
    offering_id: UUID
    offering_version_id: UUID
    offering_key: str
    version: int
    requirement_ids: tuple[UUID, ...]


class CatalogBootstrapHandler(Protocol):
    async def create_resource_capability(
        self, command: CreateResourceCapabilityCommand
    ) -> ResourceCapabilityState: ...

    async def create_offering(self, command: CreateOfferingCommand) -> OfferingBootstrapState: ...


async def create_resource_capability(
    handler: CatalogBootstrapHandler,
    command: CreateResourceCapabilityCommand,
) -> ResourceCapabilityState:
    if not command.idempotency_key:
        raise CatalogInvalidInput("idempotency_key is required")
    if not command.capability_key.strip() or not command.display_name.strip():
        raise CatalogInvalidInput("capability_key and display_name are required")
    return await handler.create_resource_capability(command)


async def create_offering(
    handler: CatalogBootstrapHandler,
    command: CreateOfferingCommand,
) -> OfferingBootstrapState:
    if not command.idempotency_key:
        raise CatalogInvalidInput("idempotency_key is required")
    if not command.offering_key.strip() or not command.display_name.strip():
        raise CatalogInvalidInput("offering_key and display_name are required")
    _validate_duration(command)
    if command.unit_label is not None and not 1 <= len(command.unit_label.strip()) <= 40:
        raise CatalogInvalidInput("unit_label must contain between 1 and 40 characters")
    if len({item.capability_id for item in command.requirements}) != len(command.requirements):
        raise CatalogInvalidInput("requirements must not repeat capability_id")
    if any(item.quantity <= 0 for item in command.requirements):
        raise CatalogInvalidInput("requirement quantity must be positive")
    _validate_reservation_policy(command.reservation_policy)
    return await handler.create_offering(command)


def _validate_duration(command: CreateOfferingCommand) -> None:
    # A bookable offering consumes capacity for a duration; a non-bookable
    # product (priced per unit, quoted through Requests) may have none, but then
    # it must at least be requestable or it could never be used.
    if command.slot_step_minutes <= 0:
        raise CatalogInvalidInput("slot_step_minutes must be positive")
    duration = command.duration_minutes
    if duration is not None and not 1 <= duration <= MAX_DURATION_MINUTES:
        raise CatalogInvalidInput("duration_minutes must be between 1 and 1440")
    if duration is None and command.bookable:
        raise CatalogInvalidInput("duration_minutes is required when bookable is true")
    if duration is None and not command.requestable:
        raise CatalogInvalidInput(
            "an offering without duration_minutes must be requestable when it is not bookable"
        )


def _validate_reservation_policy(policy: ReservationPolicyInput) -> None:
    if any(value <= 0 for value in policy.reminders_before_minutes):
        raise CatalogInvalidInput("reminders_before_minutes must contain positive integers")
    if (
        policy.attendance_request_before_minutes is not None
        and policy.attendance_request_before_minutes <= 0
    ):
        raise CatalogInvalidInput("attendance_request_before_minutes must be positive")
    if policy.no_show_after_minutes is not None and policy.no_show_after_minutes <= 0:
        raise CatalogInvalidInput("no_show_after_minutes must be positive")
    if policy.slot_recovery_minimum_lead_minutes <= 0:
        raise CatalogInvalidInput("slot_recovery_minimum_lead_minutes must be positive")
    channel_policy = policy.channel_policy
    communications_enabled = (
        policy.confirmation
        or bool(policy.reminders_before_minutes)
        or policy.attendance_confirmation_required
    )
    if communications_enabled and channel_policy is None:
        raise CatalogInvalidInput(
            "channel_policy is required when reservation communications are enabled"
        )
    if channel_policy is None:
        return
    if not channel_policy.channels:
        raise CatalogInvalidInput("channel_policy.channels must not be empty")
    if len(set(channel_policy.channels)) != len(channel_policy.channels):
        raise CatalogInvalidInput("channel_policy.channels must be unique")
    if channel_policy.provider_key is not None and not channel_policy.provider_key.strip():
        raise CatalogInvalidInput("channel_policy.provider_key must not be blank")
    for field, value in (
        ("reconcile_after_seconds", channel_policy.reconcile_after_seconds),
        ("retry_after_seconds", channel_policy.retry_after_seconds),
    ):
        if value < 30 or value > 86400:
            raise CatalogInvalidInput(f"channel_policy.{field} must be between 30 and 86400")
