"""Waitlist offers deferred past the patient quiet hours (pure domain, audit 2026-12-01).

Plausible defects: an offer issued after the window although the candidate would not
have the whole 30 minutes before the start minus the service's lead (a 07:10 slot offered
at 07:00); the lead ignored; the worthwhile check made at the window end instead of the
spread instant the offer really goes out; every freed time of the night released at the
same second (no anti-ban spread, INV-SEND-SPREAD-001) or a spread that is not stable.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from request_engine.modules.queue.domain.slot_offer_quiet_hours import (
    RELEASE_SPREAD,
    offer_after_window,
    release_offset,
)

# 07:00 in Santo Domingo (UTC-4) on 2030-01-08.
WINDOW_END = datetime(2030, 1, 8, 11, 0, tzinfo=UTC)
WINDOW = timedelta(minutes=30)
LEAD = timedelta(minutes=120)
OPPORTUNITY = UUID("00000000-0000-4000-8000-000000000001")


def _offer(slot: datetime, opportunity: UUID = OPPORTUNITY) -> datetime | None:
    return offer_after_window(
        opportunity_id=opportunity,
        window_end=WINDOW_END,
        offer_window=WINDOW,
        slot_start=slot,
        minimum_lead=LEAD,
    )


def test_released_at_night_is_offered_after_window_end_within_the_spread() -> None:
    issue_at = _offer(WINDOW_END + timedelta(hours=4))
    assert issue_at is not None
    assert WINDOW_END <= issue_at <= WINDOW_END + RELEASE_SPREAD
    assert issue_at == WINDOW_END + release_offset(OPPORTUNITY)  # stable on replay


def test_night_releases_do_not_leave_at_the_same_second() -> None:
    offsets = {release_offset(UUID(int=index)) for index in range(1, 21)}
    assert len(offsets) > 10
    assert all(timedelta(0) <= value <= RELEASE_SPREAD for value in offsets)


def test_worthwhile_check_uses_the_spread_instant() -> None:
    issue_at = WINDOW_END + release_offset(OPPORTUNITY)
    exact = issue_at + WINDOW + LEAD
    assert _offer(exact) == issue_at
    assert _offer(exact - timedelta(seconds=1)) is None


def test_slot_too_early_after_the_window_is_never_offered() -> None:
    assert _offer(WINDOW_END + timedelta(minutes=10)) is None  # 07:10: no time at all
