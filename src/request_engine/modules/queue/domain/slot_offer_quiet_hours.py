"""Waitlist offers and the organization's patient quiet hours (audit 2026-12-01).

An offer of a freed time is never sent inside the quiet window (default 21:00-07:00 in
the slot's local clock). When a time is freed, or the next candidate would be offered,
inside the window, the offer is issued at the window end, but only when the candidate
would still have the whole offer window and the service's minimum lead before the slot
starts::

    window_end + offer_window <= slot_start - minimum_lead

Otherwise nothing is offered: an offer that leaves the patient no time to answer, or a
time too close to plan for, is worse than none. Each expiry or decline inside the window
follows the same rule, so the waitlist is never walked through at night.
"""

from datetime import datetime, timedelta

# The shortest window a candidate ever gets (an expiry or decline repeats the previous
# window, never less than this).
MINIMUM_OFFER_WINDOW = timedelta(seconds=30)


def offer_at_window_end(
    *,
    window_end: datetime,
    offer_window: timedelta,
    slot_start: datetime,
    minimum_lead: timedelta,
) -> datetime | None:
    """When to issue the deferred offer (the window end), or None when it is not worth it."""

    if window_end + offer_window <= slot_start - minimum_lead:
        return window_end
    return None
