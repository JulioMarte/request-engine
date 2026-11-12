"""The one notification scheduler other modules use (N1, design notificaciones §2.2).

A domain module that owns an anchor (a receivable's due date, later an appointment
start or a subscription period) opens an **occurrence** in ITS OWN transaction: the
subject (``source_kind`` + ``source_id``), a ``generation`` (the subject's revision: a
new generation replaces the previous occurrence), the anchor, the recipient and the
program's steps. Communications expands the steps into rows, each fired by one
ScheduledAction ``communications/notification_step.fire`` v1. Because the calls run in
the caller's transaction, a domain stop (paid, cancelled) cancels pending steps and
their still-pending tasks atomically with the domain change.

Just before each step creates its CommunicationTask, Communications asks the owner
again through the ``SubjectDueCheck`` registered for the ``source_kind`` (in the same
dispatching transaction, the ``FollowUpRecallGuard`` pattern) and skips the step with a
recorded reason when it is no longer due. Quiet hours, organization channel policy and
delivery escalation then apply to the task exactly as to any other task.

Seams left for N2/N3/N6 (not used yet): ``PreferenceCheck`` before each step,
``sender_hint`` on steps and tasks, and occurrences opened by a recurring anchor
generator (subscriptions) through this same contract.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Protocol
from uuid import UUID

MAX_OFFSET_DAYS = 400
MAX_DISPATCH_SPREAD = timedelta(hours=1)

NOTIFICATION_STEP_ACTION = "notification_step.fire"
NOTIFICATION_STEP_ACTION_VERSION = 1

__all__ = [
    "NOTIFICATION_STEP_ACTION",
    "NOTIFICATION_STEP_ACTION_VERSION",
    "DueVerdict",
    "NotificationScheduler",
    "OccurrenceRequest",
    "PlannedNotificationStep",
    "PreferenceCheck",
    "ProgramInvalid",
    "ProgramStep",
    "SubjectDueCheck",
]


class ProgramInvalid(ValueError):
    """A program or occurrence request is outside its closed shape."""


@dataclass(frozen=True, slots=True)
class ProgramStep:
    """One step of a ladder.

    ``expires_after``: how long after its due instant the step may still be delivered
    (None = until the anchor, e.g. an appointment start). ``optional``: an extra step
    (a second channel, a courtesy recall) that the daily fatigue guard may skip;
    non-optional steps are never fatigue-limited at creation (today's behavior).
    ``template_key`` defaults to the purpose. ``dispatch_spread`` spreads a step's
    send after its due instant (anti-ban, ``send_spreading``).
    """

    purpose: str
    offset_days: int = 0
    offset_minutes: int = 0
    local_time: time | None = None
    expires_after: timedelta | None = None
    optional: bool = False
    template_key: str | None = None
    dispatch_spread: timedelta = timedelta(0)

    def __post_init__(self) -> None:
        if not self.purpose:
            raise ProgramInvalid("purpose is required")
        if not -MAX_OFFSET_DAYS <= self.offset_days <= MAX_OFFSET_DAYS:
            raise ProgramInvalid(f"offset_days must be within ±{MAX_OFFSET_DAYS}")
        if abs(self.offset_minutes) > 24 * 60 * 30:
            raise ProgramInvalid("offset_minutes must be within ±30 days")
        if self.local_time is not None and (
            self.local_time.tzinfo is not None or self.offset_minutes != 0
        ):
            raise ProgramInvalid("local_time is a wall-clock time and excludes offset_minutes")
        if self.expires_after is not None and self.expires_after <= timedelta(0):
            raise ProgramInvalid("expires_after must be positive")
        if not timedelta(0) <= self.dispatch_spread <= MAX_DISPATCH_SPREAD:
            raise ProgramInvalid("dispatch_spread must be between 0 and 1 hour")

    def as_data(self) -> dict[str, object]:
        """Durable JSON form (frozen on the occurrence and stored programs)."""

        return {
            "purpose": self.purpose,
            "offset_days": self.offset_days,
            "offset_minutes": self.offset_minutes,
            "local_time": self.local_time.isoformat() if self.local_time else None,
            "expires_after_seconds": (
                int(self.expires_after.total_seconds()) if self.expires_after else None
            ),
            "optional": self.optional,
            "template_key": self.template_key,
            "dispatch_spread_seconds": int(self.dispatch_spread.total_seconds()),
        }


def step_from_data(data: dict[str, object]) -> ProgramStep:
    """Inverse of ``ProgramStep.as_data`` (stored programs)."""

    try:
        local = data.get("local_time")
        expires = data.get("expires_after_seconds")
        spread = data.get("dispatch_spread_seconds", 0)
        template = data.get("template_key")
        return ProgramStep(
            purpose=str(data["purpose"]),
            offset_days=_int(data.get("offset_days", 0)),
            offset_minutes=_int(data.get("offset_minutes", 0)),
            local_time=time.fromisoformat(local) if isinstance(local, str) else None,
            expires_after=timedelta(seconds=_int(expires)) if expires is not None else None,
            optional=data.get("optional") is True,
            template_key=template if isinstance(template, str) else None,
            dispatch_spread=timedelta(seconds=_int(spread)),
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise ProgramInvalid(f"invalid stored program step: {exc}") from exc


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProgramInvalid("program step numbers must be integers")
    return value


@dataclass(frozen=True, slots=True)
class OccurrenceRequest:
    organization_id: UUID
    program_key: str
    source_kind: str
    source_id: UUID
    generation: str
    anchor_at: datetime
    timezone: str
    recipient_party_id: UUID
    steps: tuple[ProgramStep, ...]
    # Task identity of each step: ``task_source_kind`` / dedupe ``{prefix}:{step_id}:v1``.
    task_source_kind: str
    task_dedupe_prefix: str
    render_context: dict[str, object]


@dataclass(frozen=True, slots=True)
class PlannedNotificationStep:
    purpose: str
    due_at: datetime


@dataclass(frozen=True, slots=True)
class DueVerdict:
    """``skip_reason`` None = still due; ``render_context`` replaces the frozen snapshot
    (the owner's current words) when given."""

    skip_reason: str | None
    render_context: dict[str, object] | None = None


class SubjectDueCheck(Protocol):
    async def still_due(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        source_id: UUID,
        generation: str,
        purpose: str,
    ) -> DueVerdict: ...


class PreferenceCheck(Protocol):
    """N2 seam: the recipient's preference for this purpose; a reason string skips."""

    async def refusal(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        recipient_party_id: UUID,
        purpose: str,
    ) -> str | None: ...


class NotificationScheduler(Protocol):
    async def open_occurrence(self, transaction: object, request: OccurrenceRequest) -> UUID:
        """Open (or find, same generation) the subject's occurrence; a new generation
        stops the previous one. Returns the occurrence id."""
        ...

    async def stop_occurrences(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        source_kind: str,
        source_id: UUID,
        reason: str,
    ) -> int:
        """Stop the subject's active occurrences; returns how many steps were cancelled
        (planned steps and the still-pending tasks of created ones)."""
        ...

    async def planned_steps(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        source_kind: str,
        source_ids: tuple[UUID, ...],
    ) -> dict[UUID, tuple[PlannedNotificationStep, ...]]: ...
