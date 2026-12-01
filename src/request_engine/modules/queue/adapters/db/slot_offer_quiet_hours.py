"""Quiet hours for waitlist offers: the slot's clock and the deferred offer (audit 2026-12-01).

Runs inside the offering transaction, under the SlotOpportunity row lock (the root every
offer, expiry, decline and acceptance locks first). Deferral appends one ScheduledAction
(``waitlist.offer_after_quiet_hours``) for the window end, the same durable worker
mechanism as the offer expiry; nothing else is written, so the opportunity stays ``open``
and its capacity is not held through the night.
"""

import logging
import math
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.domain.slot_offer_quiet_hours import (
    MINIMUM_OFFER_WINDOW,
    offer_at_window_end,
)
from request_engine.platform.scheduling.store import schedule_action

logger = logging.getLogger(__name__)

OFFER_AFTER_QUIET_HOURS_ACTION_TYPE = "waitlist.offer_after_quiet_hours"
OFFER_AFTER_QUIET_HOURS_ACTION_VERSION = 1


async def slot_timezone(
    session: AsyncSession, organization_id: UUID, location_id: UUID | None
) -> str | None:
    """The freed time's local clock: its Location's timezone, else the organization's."""

    return cast(
        str | None,
        (
            await session.execute(
                text(
                    """
                    SELECT COALESCE(l.timezone, o.default_timezone)
                      FROM request_engine.organizations o
                      LEFT JOIN request_engine.locations l
                        ON l.organization_id = o.id AND l.id = :location_id
                     WHERE o.id = :organization_id
                    """
                ),
                {"organization_id": organization_id, "location_id": location_id},
            )
        ).scalar_one_or_none(),
    )


def offer_window(requested_expires_at: datetime, db_now: datetime) -> timedelta:
    """The window the candidate would get, in whole seconds (never below the minimum)."""

    seconds = math.ceil((requested_expires_at - db_now).total_seconds())
    return max(timedelta(seconds=seconds), MINIMUM_OFFER_WINDOW)


async def defer_offer_past_quiet_hours(
    session: AsyncSession,
    *,
    organization_id: UUID,
    principal_id: UUID,
    opportunity: RowMapping,
    window_end: datetime,
    window: timedelta,
) -> datetime | None:
    """Schedule the offer for the window end when still worth it; the instant, or None."""

    opportunity_id = cast(UUID, opportunity["id"])
    issue_at = offer_at_window_end(
        window_end=window_end,
        offer_window=window,
        slot_start=cast(datetime, opportunity["start_at"]),
        minimum_lead=timedelta(minutes=cast(int, opportunity["minimum_lead_minutes"])),
    )
    if issue_at is None:
        logger.info(
            "slot_offer_skipped_quiet_hours",
            extra={
                "organization_id": str(organization_id),
                "slot_opportunity_id": str(opportunity_id),
                "quiet_window_end": window_end.isoformat(),
            },
        )
        return None
    window_seconds = int(window.total_seconds())
    # Same instant, same work: the key names every payload field, so a second deferral
    # of the same opportunity (another expiry or decline that night) never conflicts;
    # whichever runs second finds the offer already issued.
    await schedule_action(
        session,
        organization_id=organization_id,
        owner_module="queue",
        action_type=OFFER_AFTER_QUIET_HOURS_ACTION_TYPE,
        action_version=OFFER_AFTER_QUIET_HOURS_ACTION_VERSION,
        subject_kind="SlotOpportunity",
        subject_id=opportunity_id,
        dedupe_key=(
            f"slot-opportunity-quiet-offer:{opportunity_id}:{issue_at.isoformat()}"
            f":{principal_id}:{window_seconds}"
        ),
        execute_at=issue_at,
        payload={
            "slot_opportunity_id": str(opportunity_id),
            "principal_id": str(principal_id),
            "offer_window_seconds": window_seconds,
        },
        max_attempts=8,
    )
    return issue_at
