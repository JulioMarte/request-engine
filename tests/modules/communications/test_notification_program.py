"""Relative ladders (N1, pure): expansion against an anchor.

Plausible defects: local-time steps computed in UTC or on the wrong local day across a
DST change; exact-offset steps shifted by the zone; past or already-closed steps kept
(bursting old reminders after a late import); more steps than the cap or a purpose
outside the catalog accepted; a stored step not round-tripping.
"""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from request_engine.modules.communications.contracts.notification_programs import (
    ProgramInvalid,
    ProgramStep,
    step_from_data,
)
from request_engine.modules.communications.domain.notification_program import (
    MAX_STEPS,
    expand_program,
    validate_program,
)

NY = "America/New_York"
_DAY = timedelta(days=1)


def test_local_time_steps_land_on_the_anchor_local_day_across_dst() -> None:
    # 2030-03-10 is the US spring-forward day; the anchor is local midnight on 03-12.
    anchor = datetime(2030, 3, 12, tzinfo=ZoneInfo(NY))
    steps = (
        ProgramStep("payment_due_soon", offset_days=-3, local_time=time(9, 0), expires_after=_DAY),
        ProgramStep("payment_due_today", local_time=time(9, 0), expires_after=_DAY),
    )
    planned = expand_program(
        steps, anchor_at=anchor, timezone=NY, now=datetime(2030, 1, 1, tzinfo=UTC)
    )
    # 03-09 09:00 EST = 14:00 UTC; 03-12 09:00 EDT = 13:00 UTC.
    assert [(p.ordinal, p.due_at) for p in planned] == [
        (1, datetime(2030, 3, 9, 14, tzinfo=UTC)),
        (2, datetime(2030, 3, 12, 13, tzinfo=UTC)),
    ]


def test_exact_offsets_past_and_closed_windows() -> None:
    anchor = datetime(2030, 5, 1, 15, tzinfo=UTC)
    steps = (
        ProgramStep("appointment_reminder", offset_minutes=-24 * 60),
        ProgramStep("attendance_confirmation_request", offset_minutes=-120),
        ProgramStep("follow_up_due", offset_days=2, expires_after=timedelta(days=1)),
        # Due after the anchor without its own window: closed before it opens.
        ProgramStep("payment_overdue", offset_days=1),
    )
    now = datetime(2030, 5, 1, 0, tzinfo=UTC)  # after the -24 h step
    planned = expand_program(steps, anchor_at=anchor, timezone="UTC", now=now)
    assert [(p.ordinal, p.due_at, p.expires_at) for p in planned] == [
        (2, datetime(2030, 5, 1, 13, tzinfo=UTC), anchor),
        (3, datetime(2030, 5, 3, 15, tzinfo=UTC), datetime(2030, 5, 4, 15, tzinfo=UTC)),
    ]


def test_program_shape_is_closed() -> None:
    with pytest.raises(ProgramInvalid):
        validate_program(tuple(ProgramStep("payment_overdue") for _ in range(MAX_STEPS + 1)))
    with pytest.raises(ProgramInvalid):
        validate_program((ProgramStep("marketing_blast"),))
    with pytest.raises(ProgramInvalid):
        ProgramStep("payment_overdue", local_time=time(9, 0), offset_minutes=5)
    with pytest.raises(ProgramInvalid):
        ProgramStep("payment_overdue", dispatch_spread=timedelta(hours=2))
    step = ProgramStep(
        "payment_due_soon",
        offset_days=-3,
        local_time=time(9, 0),
        expires_after=timedelta(days=1),
        optional=True,
        dispatch_spread=timedelta(minutes=10),
    )
    assert step_from_data(step.as_data()) == step
