from dataclasses import dataclass, field
from typing import Literal, Protocol, cast
from uuid import UUID

from request_engine.modules.catalog.application.commands.bootstrap_catalog import (
    ChannelPolicyInput,
)
from request_engine.modules.catalog.application.errors import CatalogInvalidInput

DeclineAction = Literal["keep", "cancel"]
# Validation of the configured value (ten years), not a limit on any model call.
MAX_FOLLOW_UP_AFTER_DAYS = 3660
NoResponseAction = Literal["keep"]
# How the service is attended (F1, ADR 0030): by appointment time, by arrival order (a
# service queue, no times offered) or both. Absent from stored JSON = appointment.
AttendanceMode = Literal["appointment", "arrival", "both"]
ATTENDANCE_MODES: tuple[AttendanceMode, ...] = ("appointment", "arrival", "both")
DEFAULT_ATTENDANCE_MODE: AttendanceMode = "appointment"


@dataclass(frozen=True, slots=True)
class BookingAttendancePolicyInput:
    confirmation_required: bool = False
    attendance_request_before_minutes: int | None = None
    decline_action: DeclineAction = "keep"
    no_response_action: NoResponseAction = "keep"
    no_show_after_minutes: int | None = None


@dataclass(frozen=True, slots=True)
class BookingCommunicationsPolicyInput:
    confirmation: bool = False
    reminders_before_minutes: tuple[int, ...] = ()
    channel_policy: ChannelPolicyInput | None = None
    # Follow-up recall: days after an attended visit; None turns the recall off.
    follow_up_after_days: int | None = None


@dataclass(frozen=True, slots=True)
class BookingSlotRecoveryPolicyInput:
    enabled: bool = False
    minimum_lead_minutes: int = 30


@dataclass(frozen=True, slots=True)
class BookingPolicyInput:
    slot_step_minutes: int = 30
    attendance: BookingAttendancePolicyInput = field(default_factory=BookingAttendancePolicyInput)
    communications: BookingCommunicationsPolicyInput = field(
        default_factory=BookingCommunicationsPolicyInput
    )
    slot_recovery: BookingSlotRecoveryPolicyInput = field(
        default_factory=BookingSlotRecoveryPolicyInput
    )
    attendance_mode: AttendanceMode = DEFAULT_ATTENDANCE_MODE


@dataclass(frozen=True, slots=True)
class SetOfferingVersionBookingPolicyCommand:
    organization_id: UUID
    principal_id: UUID
    authority_party_id: UUID
    offering_version_id: UUID
    expected_revision: int
    policy: BookingPolicyInput
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class OfferingVersionBookingPolicyState:
    offering_version_id: UUID
    booking_policy_revision: int
    policy: BookingPolicyInput


class SetOfferingVersionBookingPolicyHandler(Protocol):
    async def set_offering_version_booking_policy(
        self, command: SetOfferingVersionBookingPolicyCommand
    ) -> OfferingVersionBookingPolicyState: ...


async def set_offering_version_booking_policy(
    handler: SetOfferingVersionBookingPolicyHandler,
    command: SetOfferingVersionBookingPolicyCommand,
) -> OfferingVersionBookingPolicyState:
    if not command.idempotency_key:
        raise CatalogInvalidInput("idempotency_key is required")
    if command.expected_revision < 0:
        raise CatalogInvalidInput("expected_revision must be zero (bootstrap policy) or positive")
    validate_booking_policy(command.policy)
    return await handler.set_offering_version_booking_policy(command)


def validate_booking_policy(policy: BookingPolicyInput) -> None:
    if policy.slot_step_minutes <= 0:
        raise CatalogInvalidInput("slot_step_minutes must be positive")
    if policy.attendance_mode not in ATTENDANCE_MODES:
        raise CatalogInvalidInput("attendance_mode must be appointment, arrival or both")
    attendance = policy.attendance
    if attendance.attendance_request_before_minutes is not None and (
        attendance.attendance_request_before_minutes <= 0
    ):
        raise CatalogInvalidInput("attendance.attendance_request_before_minutes must be positive")
    if attendance.decline_action not in ("keep", "cancel"):
        raise CatalogInvalidInput("attendance.decline_action must be keep or cancel")
    if attendance.no_response_action != "keep":
        raise CatalogInvalidInput("attendance.no_response_action supports only keep in V3 baseline")
    if attendance.no_show_after_minutes is not None and attendance.no_show_after_minutes <= 0:
        raise CatalogInvalidInput("attendance.no_show_after_minutes must be positive")
    communications = policy.communications
    if any(value <= 0 for value in communications.reminders_before_minutes):
        raise CatalogInvalidInput(
            "communications.reminders_before_minutes must contain positive integers"
        )
    follow_up = communications.follow_up_after_days
    if follow_up is not None and not 1 <= follow_up <= MAX_FOLLOW_UP_AFTER_DAYS:
        raise CatalogInvalidInput(
            "communications.follow_up_after_days must be between 1 and "
            f"{MAX_FOLLOW_UP_AFTER_DAYS} days"
        )
    if policy.slot_recovery.minimum_lead_minutes <= 0:
        raise CatalogInvalidInput("slot_recovery.minimum_lead_minutes must be positive")
    communications_enabled = (
        communications.confirmation
        or bool(communications.reminders_before_minutes)
        or attendance.confirmation_required
    )
    if communications_enabled and communications.channel_policy is None:
        raise CatalogInvalidInput(
            "communications.channel_policy is required when booking communications are enabled"
        )
    channel_policy = communications.channel_policy
    if channel_policy is None:
        return
    if not channel_policy.channels:
        raise CatalogInvalidInput("communications.channel_policy.channels must not be empty")
    if len(set(channel_policy.channels)) != len(channel_policy.channels):
        raise CatalogInvalidInput("communications.channel_policy.channels must be unique")
    if channel_policy.provider_key is not None and not channel_policy.provider_key.strip():
        raise CatalogInvalidInput("communications.channel_policy.provider_key must not be blank")
    for field_name, value in (
        ("reconcile_after_seconds", channel_policy.reconcile_after_seconds),
        ("retry_after_seconds", channel_policy.retry_after_seconds),
    ):
        if value < 30 or value > 86400:
            raise CatalogInvalidInput(
                f"communications.channel_policy.{field_name} must be between 30 and 86400"
            )


def booking_policy_json(policy: BookingPolicyInput) -> dict[str, object]:
    """Stored policy JSON; ``follow_up_after_days`` appears only when the recall is on and
    ``attendance_mode`` only when it is not ``appointment``."""

    channel_policy: dict[str, object] = {}
    channels = policy.communications.channel_policy
    if channels is not None:
        channel_policy = {
            "channels": list(channels.channels),
            "reconcile_after_seconds": channels.reconcile_after_seconds,
            "retry_after_seconds": channels.retry_after_seconds,
        }
        if channels.provider_key is not None:
            channel_policy["provider_key"] = channels.provider_key.strip()
    result: dict[str, object] = {
        "slot_step_minutes": policy.slot_step_minutes,
        "attendance": {
            "confirmation_required": policy.attendance.confirmation_required,
            "attendance_request_before_minutes": (
                policy.attendance.attendance_request_before_minutes
            ),
            "decline_action": policy.attendance.decline_action,
            "no_response_action": policy.attendance.no_response_action,
            "no_show_after_minutes": policy.attendance.no_show_after_minutes,
        },
        "communications": {
            "confirmation": policy.communications.confirmation,
            "reminders_before_minutes": list(policy.communications.reminders_before_minutes),
            "channel_policy": channel_policy,
        },
        "slot_recovery": {
            "enabled": policy.slot_recovery.enabled,
            "minimum_lead_minutes": policy.slot_recovery.minimum_lead_minutes,
        },
    }
    follow_up = policy.communications.follow_up_after_days
    if follow_up is not None:
        communications = cast(dict[str, object], result["communications"])
        communications["follow_up_after_days"] = follow_up
    if policy.attendance_mode != DEFAULT_ATTENDANCE_MODE:
        # Only when not the default, so policies stored before F1 keep their JSON.
        result["attendance_mode"] = policy.attendance_mode
    return result
