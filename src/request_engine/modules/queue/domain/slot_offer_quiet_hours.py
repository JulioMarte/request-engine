"""Waitlist offers and the organization's patient quiet hours (audit 2026-12-01).

An offer of a freed time is never sent inside the quiet window (default 21:00-07:00 in
the slot's local clock). The offer is not issued when ``now`` is inside the window, nor
when ``now + ISSUE_MARGIN`` is (an offer issued at 20:59:59 would be dispatched, after
the anti-ban spread and the worker's latency, inside the window and dropped while its
hold stayed alive). It is then issued after the window end, at a deterministic
per-opportunity offset in ``[0, RELEASE_SPREAD]`` (the same 45-minute release spread as
any patient notice deferred by quiet hours, INV-SEND-SPREAD-001: the night's freed times
do not all leave the organization's number at 07:00:00), but only when the candidate
would still have the whole offer window and the service's minimum lead before the slot
starts, judged at that shifted instant::

    issue_at + offer_window <= slot_start - minimum_lead

Otherwise nothing is offered: an offer that leaves the patient no time to answer, or a
time too close to plan for, is worse than none. Each expiry or decline inside the window
follows the same rule, so the waitlist is never walked through at night.

A slot whose Location and organization have no timezone is judged in the platform's
default clock ``PLATFORM_DEFAULT_TIMEZONE`` (every organization today is in the
Dominican Republic), never left without quiet hours.
"""

import hashlib
from datetime import datetime, timedelta
from uuid import UUID

# The shortest window a candidate ever gets (an expiry or decline repeats the previous
# window, never less than this).
MINIMUM_OFFER_WINDOW = timedelta(seconds=30)
# An offer is not issued when the window starts within this margin (dispatch spread of
# the notice plus worker latency).
ISSUE_MARGIN = timedelta(minutes=2)
# Deferred offers are released at window end + [0, 45 min] (INV-SEND-SPREAD-001).
RELEASE_SPREAD = timedelta(minutes=45)
PLATFORM_DEFAULT_TIMEZONE = "America/Santo_Domingo"

_SALT = b"request-engine:queue:slot-offer-quiet-release:v1:"


def release_offset(opportunity_id: UUID) -> timedelta:
    """Stable offset in ``[0, RELEASE_SPREAD]`` (whole seconds) for one opportunity."""

    seconds = int(RELEASE_SPREAD.total_seconds())
    digest = hashlib.sha256(_SALT + opportunity_id.bytes).digest()
    return timedelta(seconds=int.from_bytes(digest[:8], "big") % (seconds + 1))


def offer_after_window(
    *,
    opportunity_id: UUID,
    window_end: datetime,
    offer_window: timedelta,
    slot_start: datetime,
    minimum_lead: timedelta,
) -> datetime | None:
    """When to issue the deferred offer (window end + its release offset), or None when
    it is not worth it at that instant."""

    issue_at = window_end + release_offset(opportunity_id)
    if issue_at + offer_window <= slot_start - minimum_lead:
        return issue_at
    return None
