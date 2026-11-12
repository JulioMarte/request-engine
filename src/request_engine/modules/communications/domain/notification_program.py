"""Notification programs: declarative ladders of steps relative to an anchor (N1, pure).

Design: ``request-engine-app/docs/planes/notificaciones-genericas.md`` §2.2 (owner,
2026-11-12). A program is an ordered list of at most ``MAX_STEPS`` steps, each an offset
from the occurrence's anchor (a due date, an appointment start): ``-3 days at 09:00``,
``0 days at 09:00``, ``+3 days at 09:00`` for a payment; ``-1440 minutes`` for an
appointment. No branches, loops or owner code: the domain that owns the anchor decides
when something is due and when to stop; Communications decides whether, how and when.

Offsets with ``local_time`` land on the anchor's LOCAL date plus ``offset_days`` at that
wall-clock time in the occurrence timezone (DST: ``fold=0``, a time inside a
spring-forward gap resolves just after it, like ``datetime.combine`` + ``astimezone``).
Offsets without ``local_time`` are exact durations from the anchor instant.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from request_engine.modules.communications.contracts.notification_programs import (
    ProgramInvalid,
    ProgramStep,
)
from request_engine.modules.communications.domain.purpose_catalog import (
    CATALOG_PURPOSE_KEYS,
    PURPOSES_BY_KEY,
)

# The design asks for "about six" steps; the hard cap is 12 so the receivables policy
# range (1 before + due date + up to 10 overdue) keeps fitting one program.
MAX_STEPS = 12


def validate_program(steps: tuple[ProgramStep, ...]) -> tuple[ProgramStep, ...]:
    """At most ``MAX_STEPS`` steps, each naming a catalog purpose."""

    if len(steps) > MAX_STEPS:
        raise ProgramInvalid(f"a program has at most {MAX_STEPS} steps")
    for step in steps:
        if step.purpose not in CATALOG_PURPOSE_KEYS:
            raise ProgramInvalid(f"unknown notification purpose: {step.purpose}")
        allowed = PURPOSES_BY_KEY[step.purpose].allowed_channels
        if step.channel is not None and step.channel not in allowed:
            raise ProgramInvalid(f"{step.purpose} does not allow channel {step.channel}")
    return steps


@dataclass(frozen=True, slots=True)
class PlannedStep:
    ordinal: int
    step: ProgramStep
    due_at: datetime
    expires_at: datetime | None


def expand_program(
    steps: tuple[ProgramStep, ...],
    *,
    anchor_at: datetime,
    timezone: str,
    now: datetime,
) -> tuple[PlannedStep, ...]:
    """The concrete instants of a ladder, ordinal = position (1-based) in the program.

    Steps whose instant is not strictly after ``now`` are dropped (a late import does not
    burst old reminders), as are steps whose delivery window would already be closed.
    """

    validate_program(steps)
    if anchor_at.utcoffset() is None or now.utcoffset() is None:
        raise ProgramInvalid("anchor_at and now must be timezone-aware")
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ProgramInvalid(f"unknown timezone: {timezone}") from exc
    anchor_local_date = anchor_at.astimezone(zone).date()
    planned: list[PlannedStep] = []
    for ordinal, step in enumerate(steps, start=1):
        if step.local_time is not None:
            day = anchor_local_date + timedelta(days=step.offset_days)
            due_at = datetime.combine(day, step.local_time, tzinfo=zone).astimezone(UTC)
        else:
            due_at = anchor_at + timedelta(days=step.offset_days, minutes=step.offset_minutes)
        if due_at <= now and step.catch_up:
            due_at = now  # a late (restored) step fires now instead of being dropped
        expires_at: datetime | None
        if step.open_ended:
            expires_at = None
        else:
            expires_at = due_at + step.expires_after if step.expires_after else anchor_at
        if (due_at > now or step.catch_up) and (expires_at is None or expires_at > due_at):
            planned.append(PlannedStep(ordinal, step, due_at, expires_at))
    return tuple(planned)
