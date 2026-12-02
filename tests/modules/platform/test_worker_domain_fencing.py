from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

import pytest

from request_engine.modules.booking.adapters.db.lifecycle_scheduling import (
    NO_SHOW_ACTION_TYPE,
    NO_SHOW_ACTION_VERSION,
)
from request_engine.modules.booking.adapters.worker.no_show import NoShowScheduledHandler
from request_engine.modules.booking.application.commands.evaluate_no_show import (
    EvaluateNoShowCommand,
    evaluate_no_show,
)
from request_engine.modules.booking.contracts.attendance import ReservationAttendanceState
from request_engine.modules.queue.adapters.db.slot_offer_quiet_hours import (
    OFFER_AFTER_QUIET_HOURS_ACTION_TYPE,
    OFFER_AFTER_QUIET_HOURS_ACTION_VERSION,
)
from request_engine.modules.queue.adapters.worker.slot_offer_expiry import (
    SLOT_OFFER_EXPIRY_ACTION_TYPE,
    SLOT_OFFER_EXPIRY_ACTION_VERSION,
    SlotOfferExpiryScheduledHandler,
)
from request_engine.modules.queue.application.commands.expire_slot_offer import (
    ExpireSlotOfferCommand,
    expire_slot_offer,
)
from request_engine.modules.queue.application.commands.offer_slot_after_quiet_hours import (
    OfferSlotAfterQuietHoursCommand,
)
from request_engine.modules.queue.contracts.waitlist import SlotOffer, SlotOfferResolution
from request_engine.platform.scheduling.postgres import ScheduledActionLease


class _NoShowCapture:
    def __init__(self) -> None:
        self.command: EvaluateNoShowCommand | None = None

    async def evaluate_no_show(
        self,
        command: EvaluateNoShowCommand,
    ) -> ReservationAttendanceState:
        self.command = command
        return cast(ReservationAttendanceState, object())


class _ExpiryCapture:
    def __init__(self) -> None:
        self.command: ExpireSlotOfferCommand | None = None
        self.deferred: OfferSlotAfterQuietHoursCommand | None = None

    async def expire_slot_offer(
        self,
        command: ExpireSlotOfferCommand,
    ) -> SlotOfferResolution:
        self.command = command
        return cast(SlotOfferResolution, object())

    async def offer_slot_after_quiet_hours(
        self,
        command: OfferSlotAfterQuietHoursCommand,
    ) -> SlotOffer | None:
        self.deferred = command
        return None


def _lease(
    *,
    owner_module: str,
    action_type: str,
    action_version: int,
    subject_kind: str,
    subject_id: UUID,
    payload: dict[str, object],
) -> ScheduledActionLease:
    now = datetime.now(UTC)
    return ScheduledActionLease(
        id=uuid4(),
        organization_id=uuid4(),
        claim_token=uuid4(),
        owner_module=owner_module,
        action_type=action_type,
        action_version=action_version,
        subject_kind=subject_kind,
        subject_id=subject_id,
        payload=payload,
        attempt_count=1,
        lease_until=now + timedelta(seconds=30),
    )


@pytest.mark.asyncio
@pytest.mark.unit
async def test_no_show_adapter_propagates_current_claim_to_domain_command() -> None:
    reservation_id = uuid4()
    capture = _NoShowCapture()
    lease = _lease(
        owner_module="booking",
        action_type=NO_SHOW_ACTION_TYPE,
        action_version=NO_SHOW_ACTION_VERSION,
        subject_kind="Reservation",
        subject_id=reservation_id,
        payload={"reservation_id": str(reservation_id), "lifecycle_key": "generation-1"},
    )

    await NoShowScheduledHandler(capture, worker_principal_id=uuid4()).handle(lease)

    assert capture.command is not None
    assert capture.command.scheduled_action_id == lease.id
    assert capture.command.scheduled_action_claim_token == lease.claim_token


@pytest.mark.asyncio
@pytest.mark.unit
async def test_slot_offer_expiry_adapter_propagates_current_claim_to_domain_command() -> None:
    offer_id = uuid4()
    principal_id = uuid4()
    capture = _ExpiryCapture()
    lease = _lease(
        owner_module="queue",
        action_type=SLOT_OFFER_EXPIRY_ACTION_TYPE,
        action_version=SLOT_OFFER_EXPIRY_ACTION_VERSION,
        subject_kind="SlotOffer",
        subject_id=offer_id,
        payload={
            "slot_offer_id": str(offer_id),
            "expected_revision": 1,
            "principal_id": str(principal_id),
        },
    )

    await SlotOfferExpiryScheduledHandler(capture).handle(lease)

    assert capture.command is not None
    assert capture.command.scheduled_action_id == lease.id
    assert capture.command.scheduled_action_claim_token == lease.claim_token


@pytest.mark.asyncio
@pytest.mark.unit
async def test_quiet_hours_offer_adapter_propagates_current_claim_to_domain_command() -> None:
    """The offer deferred past the quiet hours (audit 2026-12-01) is fenced like expiry."""

    opportunity_id = uuid4()
    principal_id = uuid4()
    capture = _ExpiryCapture()
    lease = _lease(
        owner_module="queue",
        action_type=OFFER_AFTER_QUIET_HOURS_ACTION_TYPE,
        action_version=OFFER_AFTER_QUIET_HOURS_ACTION_VERSION,
        subject_kind="SlotOpportunity",
        subject_id=opportunity_id,
        payload={
            "slot_opportunity_id": str(opportunity_id),
            "principal_id": str(principal_id),
            "offer_window_seconds": 1800,
        },
    )

    await SlotOfferExpiryScheduledHandler(capture).handle_offer_after_quiet_hours(lease)

    assert capture.deferred is not None
    assert capture.deferred.scheduled_action_id == lease.id
    assert capture.deferred.scheduled_action_claim_token == lease.claim_token
    assert capture.deferred.slot_opportunity_id == opportunity_id
    assert capture.deferred.offer_window_seconds == 1800


@pytest.mark.asyncio
@pytest.mark.unit
async def test_no_show_command_rejects_partial_claim_identity() -> None:
    command = EvaluateNoShowCommand(
        organization_id=uuid4(),
        principal_id=uuid4(),
        reservation_id=uuid4(),
        idempotency_key="test",
        scheduled_action_id=uuid4(),
    )

    with pytest.raises(ValueError, match="must be supplied together"):
        await evaluate_no_show(_NoShowCapture(), command)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_slot_offer_expiry_command_rejects_partial_claim_identity() -> None:
    command = ExpireSlotOfferCommand(
        organization_id=uuid4(),
        principal_id=uuid4(),
        slot_offer_id=uuid4(),
        expected_revision=1,
        idempotency_key="test",
        scheduled_action_claim_token=uuid4(),
    )

    with pytest.raises(ValueError, match="must be supplied together"):
        await expire_slot_offer(_ExpiryCapture(), command)
