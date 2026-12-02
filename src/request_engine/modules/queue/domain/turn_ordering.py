"""The calling order of one queue's service day (F7g, ``docs/v3/44-queue-order-facts.md``).

Pure: the adapter reads today's waiting entries in the F7e/Q1 *base* order (appointment
whose hour came, by start; then by admission/number) and the ordered desk facts, and
this module derives the order every reader and ``call_next`` share.

1. **Tiers** (only when a priority fact exists; without one the base order is returned
   unchanged, byte for byte): urgent entries first, by when the priority was set; then,
   in base order, the appointment tier, preferential entries, and everybody else.
2. **Visitors** (``visitor`` priority, e.g. visitadores médicos) do not take a tier: they
   are interleaved between patients. ``n = visitor_every_n_patients``; ``c`` = patients
   called since the last visitor call of the day. The next visitor sits after the next
   ``max(n - c, 0)`` callable patients (present and not held; a remote or held patient
   keeps its place but does not count as «seen»), the following visitors every ``n``
   callable patients; ``n = 0`` puts every visitor after every patient. Urgent entries
   always precede visitors and, being called first, count as patients seen (so the
   order shown now is the order the calls will follow). The owner's ``visitor_slot``
   (2026-11-17) may instead put every visitor at the ``start`` (right after the urgent
   entries, before every patient) or at the ``end`` (after every patient), in base order.
3. **Manual placements** apply last, in creation order, the latest per entry: the entry
   is removed and re-inserted just before its anchor when the anchor is still waiting
   today, at the end when there is no anchor; when the anchor left (called, gone,
   another day) the placement degrades to nothing and the entry keeps the position
   steps 1-2 gave it. A priority fact newer than the entry's latest placement supersedes
   that placement (the latest desk action on the entry wins).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from request_engine.modules.queue.domain.turn_policy import VisitorSlot


class TurnPriority(StrEnum):
    NONE = "none"
    URGENT = "urgent"
    PREFERENTIAL = "preferential"
    VISITOR = "visitor"


@dataclass(frozen=True, slots=True)
class WaitingTurn:
    """One waiting entry of today, listed in the base order."""

    entry_id: UUID
    present: bool
    held: bool
    appointment_due: bool
    priority: TurnPriority = TurnPriority.NONE
    priority_set_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class TurnPlacement:
    """The latest placement fact of one entry (``before_entry_id`` None = at the end)."""

    entry_id: UUID
    before_entry_id: UUID | None
    created_at: datetime


def derive_turn_order(
    base: Sequence[WaitingTurn],
    placements: Sequence[TurnPlacement] = (),
    *,
    visitor_every_n_patients: int = 3,
    patients_since_last_visitor: int = 0,
    visitor_slot: VisitorSlot = VisitorSlot.BETWEEN,
) -> tuple[UUID, ...]:
    """Entry ids of today's waiting entries in calling order."""

    if visitor_every_n_patients < 0:
        raise ValueError("visitor_every_n_patients must not be negative")
    ordered = _tiered(base, visitor_every_n_patients, patients_since_last_visitor, visitor_slot)
    return _placed(ordered, base, placements)


def _tiered(
    base: Sequence[WaitingTurn], every_n: int, since_last: int, slot: VisitorSlot
) -> list[WaitingTurn]:
    if all(turn.priority is TurnPriority.NONE for turn in base):
        return list(base)
    index = {turn.entry_id: position for position, turn in enumerate(base)}
    urgent = sorted(
        (turn for turn in base if turn.priority is TurnPriority.URGENT),
        key=lambda turn: (_set_at_key(turn), index[turn.entry_id]),
    )
    rest = [turn for turn in base if turn.priority is not TurnPriority.URGENT]
    appointment = [
        turn for turn in rest if turn.appointment_due and turn.priority is not TurnPriority.VISITOR
    ]
    preferential = [
        turn
        for turn in rest
        if turn.priority is TurnPriority.PREFERENTIAL and not turn.appointment_due
    ]
    regular = [
        turn for turn in rest if turn.priority is TurnPriority.NONE and not turn.appointment_due
    ]
    visitors = [turn for turn in rest if turn.priority is TurnPriority.VISITOR]
    patients = appointment + preferential + regular
    if slot is VisitorSlot.START:
        return urgent + visitors + patients
    if slot is VisitorSlot.END:
        return urgent + patients + visitors
    urgent_seen = sum(1 for turn in urgent if turn.present and not turn.held)
    return urgent + _interleave(patients, visitors, every_n, since_last + urgent_seen)


def _set_at_key(turn: WaitingTurn) -> datetime:
    if turn.priority_set_at is None:
        raise ValueError("an urgent turn needs the time its priority was set")
    return turn.priority_set_at


def _interleave(
    patients: list[WaitingTurn], visitors: list[WaitingTurn], every_n: int, since_last: int
) -> list[WaitingTurn]:
    if not visitors:
        return patients
    if every_n == 0:
        return patients + visitors
    merged: list[WaitingTurn] = []
    pending = list(visitors)
    need = max(every_n - since_last, 0)
    for patient in patients:
        if pending and need == 0:
            merged.append(pending.pop(0))
            need = every_n
        merged.append(patient)
        if patient.present and not patient.held and need > 0:
            need -= 1
    return merged + pending


def _placed(
    ordered: list[WaitingTurn],
    base: Sequence[WaitingTurn],
    placements: Sequence[TurnPlacement],
) -> tuple[UUID, ...]:
    ids = [turn.entry_id for turn in ordered]
    if not placements:
        return tuple(ids)
    priority_at = {turn.entry_id: turn.priority_set_at for turn in base}
    for placement in sorted(placements, key=lambda item: (item.created_at, item.entry_id)):
        if placement.entry_id not in priority_at:
            continue
        superseded_at = priority_at[placement.entry_id]
        if superseded_at is not None and superseded_at > placement.created_at:
            continue
        anchor = placement.before_entry_id
        if anchor is None:
            ids.remove(placement.entry_id)
            ids.append(placement.entry_id)
        elif anchor != placement.entry_id and anchor in priority_at:
            ids.remove(placement.entry_id)
            ids.insert(ids.index(anchor), placement.entry_id)
    return tuple(ids)
