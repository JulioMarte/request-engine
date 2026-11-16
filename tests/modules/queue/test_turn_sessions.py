"""Sessions (tandas) of a queue (``queue.domain.turn_sessions``, ADR 0030, F2).

Protected guarantee: INV-QUEUE-SESSION-001 (a turn belongs to one session; two active
sessions sharing a weekday never overlap; today a walk-in joins the session that already
started and a remote turn the first one that has not ended).

Plausible defects that must turn this red: an open-ended session treated as ending at
midnight even when a later session exists; an overlap missed when the earlier session
has no end, or flagged across different weekdays; a deactivated session still counted;
a walk-in before the first start left without a session; a remote turn given to a session
that already ended; repeated weekdays accepted.

Oracle: hand-written sessions and times; the production functions are only the subject.
"""

from datetime import date, time
from uuid import uuid4

import pytest

from request_engine.modules.queue.domain.turn_sessions import (
    END_OF_DAY,
    QueueSession,
    SessionShapeInvalid,
    effective_end,
    overlapping_session,
    session_for_arrival,
    session_for_remote_today,
    sessions_on,
    validate_session_shape,
)

QUEUE = uuid4()
MONDAY = date(2026, 11, 16)
TUESDAY = date(2026, 11, 17)


def session(
    name: str,
    start: time,
    end: time | None = None,
    weekdays: tuple[int, ...] = (1, 2, 3, 4, 5),
    active: bool = True,
) -> QueueSession:
    return QueueSession(
        id=uuid4(),
        queue_id=QUEUE,
        display_name=name,
        iso_weekdays=weekdays,
        starts_at=start,
        ends_at=end,
        turn_cap=None,
        remote_opens_at=None,
        active=active,
        revision=1,
    )


MORNING = session("Mañana", time(8))
AFTERNOON = session("Tarde", time(14), time(18))
SATURDAY = session("Sábado", time(9), weekdays=(6,))


def test_an_open_session_lasts_until_the_next_one_of_that_day() -> None:
    day = sessions_on((AFTERNOON, MORNING, SATURDAY), MONDAY)
    assert day == (MORNING, AFTERNOON)
    assert effective_end(day, MORNING) == time(14)
    assert effective_end(day, AFTERNOON) == time(18)
    assert effective_end((MORNING,), MORNING) == END_OF_DAY


def test_a_deactivated_or_other_weekday_session_does_not_run() -> None:
    gone = session("Noche", time(19), active=False)
    assert sessions_on((MORNING, gone, SATURDAY), TUESDAY) == (MORNING,)


def test_overlap_only_on_a_shared_weekday() -> None:
    others = (MORNING, AFTERNOON)
    # The morning has no end: it is not an overlap to start later the same day...
    assert (
        overlapping_session(iso_weekdays=(1,), starts_at=time(12), ends_at=None, others=others)
        is None
    )
    # ...but a new session whose end passes the afternoon's start is.
    assert (
        overlapping_session(iso_weekdays=(1,), starts_at=time(12), ends_at=time(15), others=others)
        == AFTERNOON
    )
    assert (
        overlapping_session(iso_weekdays=(2,), starts_at=time(8), ends_at=None, others=others)
        == MORNING
    )
    assert (
        overlapping_session(iso_weekdays=(6, 7), starts_at=time(8), ends_at=None, others=others)
        is None
    )


def test_walk_in_joins_the_session_that_already_started() -> None:
    day = (MORNING, AFTERNOON)
    assert session_for_arrival(day, time(7)) == MORNING
    assert session_for_arrival(day, time(13, 59)) == MORNING
    assert session_for_arrival(day, time(14)) == AFTERNOON
    assert session_for_arrival((), time(9)) is None


def test_remote_today_goes_to_the_first_session_not_ended() -> None:
    day = (MORNING, AFTERNOON)
    assert session_for_remote_today(day, time(9)) == MORNING
    assert session_for_remote_today(day, time(14)) == AFTERNOON
    assert session_for_remote_today(day, time(18)) is None


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"display_name": " Mañana"}, "display_name_invalid"),
        ({"iso_weekdays": (1, 1)}, "weekdays_repeated"),
        ({"iso_weekdays": (0,)}, "weekdays_invalid"),
        ({"ends_at": time(8)}, "ends_before_start"),
        ({"turn_cap": 0}, "turn_cap_invalid"),
        ({"remote_opens_at": time(12), "ends_at": time(12)}, "remote_opens_after_end"),
    ],
)
def test_invalid_shapes_are_refused(kwargs: dict[str, object], reason: str) -> None:
    values: dict[str, object] = {
        "display_name": "Mañana",
        "iso_weekdays": (3, 1),
        "starts_at": time(8),
        "ends_at": None,
        "turn_cap": None,
        "remote_opens_at": None,
        **kwargs,
    }
    with pytest.raises(SessionShapeInvalid) as raised:
        validate_session_shape(**values)  # type: ignore[arg-type]
    assert raised.value.reason == reason


def test_valid_shape_sorts_weekdays() -> None:
    assert validate_session_shape(
        display_name="Mañana",
        iso_weekdays=(5, 1, 3),
        starts_at=time(8),
        ends_at=time(12),
        turn_cap=25,
        remote_opens_at=time(6),
    ) == (1, 3, 5)
