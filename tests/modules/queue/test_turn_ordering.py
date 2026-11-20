"""F7g calling order (``queue.domain.turn_ordering``): tiers, visitor spacing, placements.

Protected guarantees: INV-QUEUE-FIFO (no fact => the base order, unchanged),
INV-QUEUE-ORDER-001 (closed priority kinds and manual placements derive one order).

Plausible defects that must turn this red: a list without facts re-sorted (the base
order lost); urgent ordered by admission instead of by when it was set; preferential
ahead of a patient whose appointment hour came; a visitor at the head when ``n - c`` is
still positive, or a remote/held patient counted as «seen»; ``n = 0`` interleaving at
all; an anchor that left still moving the turn; placements applied in id order instead
of creation order; a newer priority not superseding an older placement; a visitor ahead
of an urgent patient.

Oracle: hand-written expected sequences for named patients; the production function is
only the subject under test.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from request_engine.modules.queue.domain.turn_ordering import (
    TurnPlacement,
    TurnPriority,
    WaitingTurn,
    derive_turn_order,
)
from request_engine.modules.queue.domain.turn_policy import VisitorSlot

pytestmark = [pytest.mark.unit]

T0 = datetime(2026, 11, 11, 13, 0, tzinfo=UTC)


class Line:
    def __init__(self) -> None:
        self.ids: dict[str, UUID] = {}
        self.turns: list[WaitingTurn] = []

    def add(
        self,
        name: str,
        *,
        present: bool = True,
        held: bool = False,
        appointment: bool = False,
        priority: TurnPriority = TurnPriority.NONE,
        set_minute: int | None = None,
    ) -> "Line":
        entry = uuid4()
        self.ids[name] = entry
        self.turns.append(
            WaitingTurn(
                entry_id=entry,
                present=present,
                held=held,
                appointment_due=appointment,
                priority=priority,
                priority_set_at=(T0 + timedelta(minutes=set_minute))
                if set_minute is not None
                else None,
            )
        )
        return self

    def placement(self, name: str, before: str | None, minute: int) -> TurnPlacement:
        return TurnPlacement(
            entry_id=self.ids[name],
            before_entry_id=self.ids[before] if before is not None else None,
            created_at=T0 + timedelta(minutes=minute),
        )

    def names(self, order: tuple[UUID, ...]) -> list[str]:
        by_id = {value: key for key, value in self.ids.items()}
        return [by_id[item] for item in order]


def test_without_facts_the_base_order_is_returned_unchanged() -> None:
    line = Line().add("cita").add("p2", present=False).add("p3", held=True).add("p4")
    assert line.names(derive_turn_order(line.turns)) == ["cita", "p2", "p3", "p4"]


def test_urgent_by_when_set_then_appointment_then_preferential_then_regular() -> None:
    line = (
        Line()
        .add("cita", appointment=True)
        .add("p2")
        .add("embarazada", priority=TurnPriority.PREFERENTIAL, set_minute=1)
        .add("urgente_tarde", priority=TurnPriority.URGENT, set_minute=9)
        .add("p5")
        .add("urgente_temprano", priority=TurnPriority.URGENT, set_minute=2)
        .add("envejeciente", priority=TurnPriority.PREFERENTIAL, set_minute=3)
    )
    assert line.names(derive_turn_order(line.turns)) == [
        "urgente_temprano",
        "urgente_tarde",
        "cita",
        "embarazada",
        "envejeciente",
        "p2",
        "p5",
    ]


def test_preferential_with_a_due_appointment_stays_in_the_appointment_tier() -> None:
    # Base order as the adapter reads it: due appointments by start, then by number.
    line = (
        Line()
        .add("cita")
        .add("cita_pref", appointment=True, priority=TurnPriority.PREFERENTIAL, set_minute=1)
        .add("p1")
        .add("pref", priority=TurnPriority.PREFERENTIAL, set_minute=2)
    )
    line.turns[0] = WaitingTurn(
        entry_id=line.ids["cita"], present=True, held=False, appointment_due=True
    )
    assert line.names(derive_turn_order(line.turns)) == ["cita", "cita_pref", "pref", "p1"]


def _visitor_line() -> Line:
    line = Line()
    line.add("v1", priority=TurnPriority.VISITOR, set_minute=0)
    for name in ("p1", "p2", "p3", "p4", "p5"):
        line.add(name)
    line.add("v2", priority=TurnPriority.VISITOR, set_minute=0)
    return line


def test_visitors_every_three_patients_from_the_start_of_the_day() -> None:
    line = _visitor_line()
    order = derive_turn_order(line.turns, visitor_every_n_patients=3)
    assert line.names(order) == ["p1", "p2", "p3", "v1", "p4", "p5", "v2"]


def test_visitor_spacing_counts_patients_already_called_since_the_last_visitor() -> None:
    line = _visitor_line()
    order = derive_turn_order(line.turns, visitor_every_n_patients=3, patients_since_last_visitor=2)
    assert line.names(order) == ["p1", "v1", "p2", "p3", "p4", "v2", "p5"]
    overdue = derive_turn_order(
        line.turns, visitor_every_n_patients=3, patients_since_last_visitor=7
    )
    assert line.names(overdue) == ["v1", "p1", "p2", "p3", "v2", "p4", "p5"]


def test_zero_puts_every_visitor_after_every_patient() -> None:
    line = _visitor_line()
    order = derive_turn_order(line.turns, visitor_every_n_patients=0)
    assert line.names(order) == ["p1", "p2", "p3", "p4", "p5", "v1", "v2"]


def test_owner_slot_start_puts_every_visitor_before_the_patients_after_urgent() -> None:
    # Owner 2026-11-17: some doctors receive the visitadores first, some at the end.
    line = _visitor_line()
    line.add("urgente", priority=TurnPriority.URGENT, set_minute=4)
    order = derive_turn_order(
        line.turns,
        visitor_every_n_patients=3,
        patients_since_last_visitor=1,
        visitor_slot=VisitorSlot.START,
    )
    assert line.names(order) == ["urgente", "v1", "v2", "p1", "p2", "p3", "p4", "p5"]


def test_owner_slot_end_puts_every_visitor_after_the_patients_whatever_the_spacing() -> None:
    line = _visitor_line()
    order = derive_turn_order(
        line.turns,
        visitor_every_n_patients=3,
        patients_since_last_visitor=9,
        visitor_slot=VisitorSlot.END,
    )
    assert line.names(order) == ["p1", "p2", "p3", "p4", "p5", "v1", "v2"]


def test_owner_slot_without_visitors_leaves_the_base_order_unchanged() -> None:
    line = Line().add("p1").add("p2", present=False).add("p3")
    for slot in VisitorSlot:
        assert line.names(derive_turn_order(line.turns, visitor_slot=slot)) == ["p1", "p2", "p3"]


def test_remote_and_held_patients_keep_their_place_but_are_not_counted_as_seen() -> None:
    line = (
        Line()
        .add("v1", priority=TurnPriority.VISITOR, set_minute=0)
        .add("casa", present=False)
        .add("p2")
        .add("afuera", held=True)
        .add("p4")
        .add("p5")
        .add("p6")
    )
    order = derive_turn_order(line.turns, visitor_every_n_patients=3)
    assert line.names(order) == ["casa", "p2", "afuera", "p4", "p5", "v1", "p6"]


def test_urgent_always_precedes_an_overdue_visitor() -> None:
    line = (
        Line()
        .add("v1", priority=TurnPriority.VISITOR, set_minute=0)
        .add("p1")
        .add("urgente", priority=TurnPriority.URGENT, set_minute=5)
    )
    order = derive_turn_order(line.turns, visitor_every_n_patients=3, patients_since_last_visitor=9)
    assert line.names(order) == ["urgente", "v1", "p1"]


def test_placement_before_an_anchor_and_at_the_end() -> None:
    line = Line().add("p1").add("p2").add("p3").add("p4")
    up = derive_turn_order(line.turns, [line.placement("p4", "p2", 1)])
    assert line.names(up) == ["p1", "p4", "p2", "p3"]
    last = derive_turn_order(line.turns, [line.placement("p1", None, 1)])
    assert line.names(last) == ["p2", "p3", "p4", "p1"]


def test_placements_apply_in_creation_order_and_an_absent_anchor_degrades_to_nothing() -> None:
    line = Line().add("p1").add("p2").add("p3").add("p4")
    gone = uuid4()  # an anchor that was called meanwhile: not among today's waiting
    order = derive_turn_order(
        line.turns,
        [
            # Listed out of creation order on purpose.
            line.placement("p3", "p1", 5),
            line.placement("p4", "p3", 2),
            TurnPlacement(entry_id=line.ids["p2"], before_entry_id=gone, created_at=T0),
        ],
    )
    # minute 2: p4 before p3 -> p1 p2 p4 p3; minute 5: p3 before p1 -> p3 p1 p2 p4.
    assert line.names(order) == ["p3", "p1", "p2", "p4"]


def test_the_desk_wins_over_tiers_but_a_newer_priority_supersedes_an_older_placement() -> None:
    line = (
        Line()
        .add("p1")
        .add("urgente", priority=TurnPriority.URGENT, set_minute=1)
        .add("p3")
        .add("pref", priority=TurnPriority.PREFERENTIAL, set_minute=9)
    )
    order = derive_turn_order(
        line.turns,
        [line.placement("p3", "urgente", 3), line.placement("pref", None, 4)],
    )
    # p3's placement (minute 3) is newer than nothing and wins over the urgent tier;
    # pref's placement (minute 4) is older than its priority (minute 9): superseded.
    assert line.names(order) == ["p3", "urgente", "pref", "p1"]


def test_negative_spacing_is_refused() -> None:
    with pytest.raises(ValueError):
        derive_turn_order((), visitor_every_n_patients=-1)


def test_an_urgent_patient_counts_as_seen_so_the_shown_order_is_the_call_order() -> None:
    line = (
        Line()
        .add("p1")
        .add("p2")
        .add("p3")
        .add("v1", priority=TurnPriority.VISITOR, set_minute=0)
        .add("urgente", priority=TurnPriority.URGENT, set_minute=1)
    )
    shown = derive_turn_order(line.turns, visitor_every_n_patients=3)
    assert line.names(shown) == ["urgente", "p1", "p2", "v1", "p3"]
    # After «urgente» is called (one patient since the last visitor) the rest is unchanged.
    after = Line()
    after.ids, after.turns = line.ids, [t for t in line.turns if t.entry_id != line.ids["urgente"]]
    rest = derive_turn_order(after.turns, visitor_every_n_patients=3, patients_since_last_visitor=1)
    assert after.names(rest) == ["p1", "p2", "v1", "p3"]
