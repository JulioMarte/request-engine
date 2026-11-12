"""The one notification scheduler other modules use (N1, design notificaciones §2.2).

A domain module that owns an anchor (a receivable's due date, an appointment start, a
visit for its follow-up recall, a recurring charge period) opens an **occurrence**: the
subject (``source_kind`` + ``source_id``), a ``generation`` (the subject's revision: a
new generation replaces the previous occurrence), the anchor, the recipient and the
program's steps. Communications expands the steps into rows, each fired by one
ScheduledAction ``communications/notification_step.fire`` v1. When the calls run in
the caller's transaction, a domain stop (paid, cancelled) cancels pending steps and
their still-pending tasks atomically with the domain change.

Just before each step creates its CommunicationTask, Communications asks the owner
again through the ``SubjectDueCheck`` registered for the ``source_kind`` (in the same
dispatching transaction, the ``FollowUpRecallGuard`` pattern) and skips the step with a
recorded reason when it is no longer due. Then, in order: the delivery window, a step
pinned to a channel the business switched off (``channel_disabled``), the
``unless_replied`` condition (``replied`` / ``nothing_to_answer``), the recipient's
preferences (``PreferenceCheck``, N2), the daily cap (N2) and the organization channel
policy. Quiet hours, organization channel policy and delivery escalation then apply to
the task exactly as to any other task.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Protocol, cast
from uuid import UUID

# 10 years: a per-service follow-up recall may be due up to 3660 days after a visit.
MAX_OFFSET_DAYS = 3660
MAX_DISPATCH_SPREAD = timedelta(hours=1)
# Channels a step may pin (``purpose_catalog.ALL_CHANNELS``).
STEP_CHANNELS = frozenset({"whatsapp", "sms", "email", "phone", "voice"})
MAX_RENDER_EXTRA_KEYS = 8

NOTIFICATION_STEP_ACTION = "notification_step.fire"
NOTIFICATION_STEP_ACTION_VERSION = 1

__all__ = [
    "NOTIFICATION_STEP_ACTION",
    "NOTIFICATION_STEP_ACTION_VERSION",
    "STEP_CHANNELS",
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
    (None = until the anchor, e.g. an appointment start); ``open_ended`` = no delivery
    deadline at all (a follow-up recall). ``optional``: an extra step (a second channel,
    a courtesy call) that the daily fatigue guard and the daily cap may skip;
    non-optional steps are never fatigue-limited. ``template_key`` defaults to the
    purpose. ``dispatch_spread`` spreads the send after the fire (anti-ban);
    ``early_spread`` fires the step up to that much BEFORE its due instant (never
    later, never before planning: appointment reminders arrive a little early, never
    late). ``catch_up``: a step whose instant already passed when the occurrence is
    opened fires now instead of being dropped (a restored follow-up recall).
    ``channel`` pins the step to one channel (e.g. ``voice``); a business that switched
    that channel off gets the step skipped ``channel_disabled``. ``unless_replied``:
    skipped ``replied`` when the recipient replied to a delivery of an earlier step of
    the same occurrence, ``nothing_to_answer`` when no earlier step was handed to a
    provider. ``render_extra``: a few scalar keys merged into the step's render context
    (``minutes_before``). ``dedupe_key``: the task's explicit dedupe key (a domain that
    keeps its historical keys); default ``{task_dedupe_prefix}:{step_id}:v1``.
    """

    purpose: str
    offset_days: int = 0
    offset_minutes: int = 0
    local_time: time | None = None
    expires_after: timedelta | None = None
    optional: bool = False
    template_key: str | None = None
    dispatch_spread: timedelta = timedelta(0)
    early_spread: timedelta = timedelta(0)
    catch_up: bool = False
    open_ended: bool = False
    channel: str | None = None
    unless_replied: bool = False
    render_extra: dict[str, object] = field(default_factory=lambda: _no_extra())
    dedupe_key: str | None = None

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
        if self.open_ended and self.expires_after is not None:
            raise ProgramInvalid("an open-ended step has no expires_after")
        for spread in (self.dispatch_spread, self.early_spread):
            if not timedelta(0) <= spread <= MAX_DISPATCH_SPREAD:
                raise ProgramInvalid("spreads must be between 0 and 1 hour")
        if self.channel is not None and self.channel not in STEP_CHANNELS:
            raise ProgramInvalid(f"unknown channel: {self.channel}")
        if len(self.render_extra) > MAX_RENDER_EXTRA_KEYS or not all(
            value is None or isinstance(value, str | int | bool)
            for value in self.render_extra.values()
        ):
            raise ProgramInvalid("render_extra holds at most 8 scalar values")
        if self.dedupe_key is not None and not 1 <= len(self.dedupe_key) <= 250:
            raise ProgramInvalid("dedupe_key must be 1-250 characters")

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
            "early_spread_seconds": int(self.early_spread.total_seconds()),
            "catch_up": self.catch_up,
            "open_ended": self.open_ended,
            "channel": self.channel,
            "unless_replied": self.unless_replied,
            "render_extra": dict(self.render_extra),
            "dedupe_key": self.dedupe_key,
        }


def _no_extra() -> dict[str, object]:
    return {}


def step_from_data(data: dict[str, object]) -> ProgramStep:
    """Inverse of ``ProgramStep.as_data`` (stored programs; absent keys = defaults)."""

    try:
        local = data.get("local_time")
        expires = data.get("expires_after_seconds")
        template = data.get("template_key")
        channel = data.get("channel")
        extra = data.get("render_extra", {})
        dedupe = data.get("dedupe_key")
        if not isinstance(extra, dict):
            raise ProgramInvalid("render_extra must be an object")
        return ProgramStep(
            purpose=str(data["purpose"]),
            offset_days=_int(data.get("offset_days", 0)),
            offset_minutes=_int(data.get("offset_minutes", 0)),
            local_time=time.fromisoformat(local) if isinstance(local, str) else None,
            expires_after=timedelta(seconds=_int(expires)) if expires is not None else None,
            optional=data.get("optional") is True,
            template_key=template if isinstance(template, str) else None,
            dispatch_spread=timedelta(seconds=_int(data.get("dispatch_spread_seconds", 0))),
            early_spread=timedelta(seconds=_int(data.get("early_spread_seconds", 0))),
            catch_up=data.get("catch_up") is True,
            open_ended=data.get("open_ended") is True,
            channel=channel if isinstance(channel, str) else None,
            unless_replied=data.get("unless_replied") is True,
            render_extra=dict(cast(dict[str, object], extra)),
            dedupe_key=dedupe if isinstance(dedupe, str) else None,
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise ProgramInvalid(f"invalid stored program step: {exc}") from exc


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProgramInvalid("program step numbers must be integers")
    return value


@dataclass(frozen=True, slots=True)
class OccurrenceRequest:
    """One subject's occurrence.

    Task identity of each step: ``task_source_kind`` + ``task_source_id`` (default: the
    step id) and dedupe ``{task_dedupe_prefix}:{step_id}:v1`` unless the step names its
    own ``dedupe_key``. ``task_not_before``: the task records the step's nominal instant
    as ``not_before`` (appointment tasks keep their historical shape). ``channel_policy``:
    the domain's own channel policy for the tasks (a service booking policy); None = the
    organization row or the patient-transactional default. ``sender_hint`` (N3): the
    caller's explicit sender, else the business's configured sender for the purpose's
    category/purpose is resolved at fire time.
    """

    organization_id: UUID
    program_key: str
    source_kind: str
    source_id: UUID
    generation: str
    anchor_at: datetime
    timezone: str
    recipient_party_id: UUID
    steps: tuple[ProgramStep, ...]
    task_source_kind: str
    task_dedupe_prefix: str
    render_context: dict[str, object]
    task_source_id: UUID | None = None
    task_not_before: bool = False
    channel_policy: dict[str, object] | None = None
    sender_hint: str | None = None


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
    """The recipient's preference for this purpose; a reason string skips (N2)."""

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
