"""Waitlist offers deferred past the patient quiet hours (pure domain, audit 2026-12-01).

Plausible defects: an offer issued at the window end although the candidate would not
have the whole 30 minutes before the start minus the service's lead (a 07:10 slot offered
at 07:00); the lead ignored; a boundary instant (exactly enough time) refused.
"""

from datetime import UTC, datetime, timedelta

from request_engine.modules.queue.domain.slot_offer_quiet_hours import offer_at_window_end

# 07:00 in Santo Domingo (UTC-4) on 2030-01-08.
WINDOW_END = datetime(2030, 1, 8, 11, 0, tzinfo=UTC)
WINDOW = timedelta(minutes=30)
LEAD = timedelta(minutes=120)


def test_released_at_night_is_offered_at_window_end_when_still_worth_it() -> None:
    slot = WINDOW_END + timedelta(hours=3)  # 10:00 local
    assert (
        offer_at_window_end(
            window_end=WINDOW_END, offer_window=WINDOW, slot_start=slot, minimum_lead=LEAD
        )
        == WINDOW_END
    )


def test_exactly_enough_time_is_still_offered() -> None:
    slot = WINDOW_END + WINDOW + LEAD
    assert (
        offer_at_window_end(
            window_end=WINDOW_END, offer_window=WINDOW, slot_start=slot, minimum_lead=LEAD
        )
        == WINDOW_END
    )


def test_slot_too_early_after_the_window_is_never_offered() -> None:
    for slot in (
        WINDOW_END + timedelta(minutes=10),  # 07:10: no time at all
        WINDOW_END + WINDOW + LEAD - timedelta(seconds=1),  # one second short
    ):
        assert (
            offer_at_window_end(
                window_end=WINDOW_END, offer_window=WINDOW, slot_start=slot, minimum_lead=LEAD
            )
            is None
        )
