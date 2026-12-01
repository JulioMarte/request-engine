"""Notification purpose catalog: one declarative source for every managed purpose (N0).

Design: ``request-engine-app/docs/planes/notificaciones-genericas.md`` §2.1 (owner,
2026-11-12). Each purpose the engine itself creates is described ONCE here; the scattered
sets (organization channel-policy vocabulary, quiet-hours "always shift", payment
purposes) are derived from it, migration ``0038_notification_catalog_programs`` seeds the
``notification_purposes`` table with the same rows (a PostgreSQL proof fails on drift)
and ``scripts/dev/export_notification_purposes.py`` writes the committed contract
``docs/contracts/notification-purposes.json`` that apps/channels consumes.

Fields describe TODAY's behavior (no behavior change in N0):

* ``category``: ``transactional`` (cannot be switched off by the patient, N2),
  ``billing``, ``reminders`` or ``promotional`` (none yet). Informational until N2.
* ``priority``: lower = more urgent (a called turn before an overdue payment before a
  recall). Informational until the global daily cap and digest (N2) order by it.
* ``default_channels``: the ladder used when neither the task, the domain policy (the
  service booking policy) nor the organization row names one. ``whatsapp, sms, email``
  is the patient-transactional sentinel; ``third_party_consent`` and the queue notices
  pin ``whatsapp`` at task level.
* ``allowed_channels``: what an organization row may order for the purpose today (every
  channel the policy parser knows); N3 narrows per purpose when senders exist.
* ``replyable`` / ``reply_kind``: how apps/channels links a reply to the notice today
  (``rememberReminder``): ``reservation`` (the appointment the notice is about),
  ``payment`` (the receivable), ``consent`` (the third-party envelope), ``queue_turn``
  (the queue turn, ADR 0030) or ``None``.
* ``quiet_hours``: ``always_shift`` (always moved to the window end), ``shift`` (moved
  only when the window end is before ``expires_at`` and the appointment start, else
  kept), ``expire`` (dropped inside the window, never sent: the same-day «no vino»
  offers and the waitlist offer, migration 0063, audit 2026-12-01).
* ``render_context``: JSON Schema of the variables the engine writes in the task's
  ``render_context`` (``additionalProperties`` stays open: older tasks may lack keys
  that were added later and producers may add keys; channels treats missing as null).

Purposes outside this catalog (free-form ``communications.create_task`` /
``ReminderPlan`` purposes such as ``medication_reminder``) stay allowed; they get no
organization channel policy and no quiet hours, exactly as before.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final, cast


class PurposeCategory(StrEnum):
    TRANSACTIONAL = "transactional"
    BILLING = "billing"
    REMINDERS = "reminders"
    PROMOTIONAL = "promotional"


class QuietHoursBehavior(StrEnum):
    SHIFT = "shift"
    ALWAYS_SHIFT = "always_shift"
    EXPIRE = "expire"


class ReplyKind(StrEnum):
    RESERVATION = "reservation"
    PAYMENT = "payment"
    CONSENT = "consent"
    # ADR 0030: the queue turn the notice is about (``queue_entry_id``; «no» = leave it).
    QUEUE_TURN = "queue_turn"


ALL_CHANNELS: Final = ("whatsapp", "sms", "email", "phone", "voice")
_SENTINEL: Final = ("whatsapp", "sms", "email")
_WHATSAPP: Final = ("whatsapp",)


@dataclass(frozen=True, slots=True)
class PurposeSpec:
    key: str
    category: PurposeCategory
    priority: int
    default_channels: tuple[str, ...]
    allowed_channels: tuple[str, ...]
    replyable: bool
    reply_kind: ReplyKind | None
    quiet_hours: QuietHoursBehavior
    description: str
    render_context: MappingProxyType[str, object]

    def __post_init__(self) -> None:
        if not 0 <= self.priority <= 100:
            raise ValueError("priority must be between 0 and 100")
        if not self.default_channels or not set(self.default_channels) <= set(
            self.allowed_channels
        ):
            raise ValueError("default_channels must be a non-empty subset of allowed_channels")
        if self.replyable != (self.reply_kind is not None):
            raise ValueError("reply_kind is set exactly when the purpose is replyable")

    def as_contract(self) -> dict[str, object]:
        """The exported, JSON-serializable shape (contract and HTTP read)."""

        return {
            "key": self.key,
            "category": self.category.value,
            "priority": self.priority,
            "default_channels": list(self.default_channels),
            "allowed_channels": list(self.allowed_channels),
            "replyable": self.replyable,
            "reply_kind": self.reply_kind.value if self.reply_kind is not None else None,
            "quiet_hours": self.quiet_hours.value,
            "description": self.description,
            "render_context_schema": _thaw(self.render_context),
        }


def _thaw(value: object) -> object:
    if isinstance(value, MappingProxyType):
        mapping = cast(Mapping[str, object], value)
        return {key: _thaw(item) for key, item in mapping.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in cast(tuple[object, ...], value)]
    return value


def _freeze(value: object) -> object:
    if isinstance(value, Mapping):
        mapping = cast(Mapping[str, object], value)
        return MappingProxyType({key: _freeze(item) for key, item in mapping.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in cast(list[object], value))
    return value


_STR = {"type": "string"}
_NSTR = {"type": ["string", "null"]}
_INSTANT = {"type": "string", "format": "date-time"}
_NINSTANT = {"type": ["string", "null"], "format": "date-time"}
_UUID = {"type": "string", "format": "uuid"}
_NUUID = {"type": ["string", "null"], "format": "uuid"}
_INT = {"type": "integer"}
_NINT = {"type": ["integer", "null"]}
_BOOL = {"type": "boolean"}

# Notice words every appointment notice carries (null when unknown).
_WORDS = {
    "service_name": _NSTR,
    "resource_name": _NSTR,
    "location_name": _NSTR,
    "location_address": _NSTR,
    "patient_name": _NSTR,
}
_LIFECYCLE = {
    "reservation_id": _UUID,
    "start_at": _INSTANT,
    "end_at": _INSTANT,
    "location_id": _NUUID,
    "timezone": _STR,
    "booked_via": {"type": "string", "enum": ["inbound_contact", "business"]},
    "booked_by_contact": {"type": ["object", "null"]},
    **_WORDS,
}
_PATIENT_NOTICE = {
    "reservation_id": _UUID,
    "location_id": _NUUID,
    "timezone": _STR,
    "offering_id": _NUUID,
    "offering_version_id": _NUUID,
    "offering_key": _NSTR,
    "resource_names": {"type": "array", "items": _STR},
    **_WORDS,
}
_RESERVATION_NOTICE = {
    **_PATIENT_NOTICE,
    "revision": _INT,
    "start_at": _INSTANT,
    "end_at": _INSTANT,
    "reason": _STR,
    "patient_reason": _NSTR,
    "previous_start_at": _INSTANT,
    "previous_end_at": _INSTANT,
    "previous_location_id": _NUUID,
    "closure_kind": _STR,
    "closure_id": _UUID,
    "closure_start_at": _INSTANT,
    "closure_end_at": _INSTANT,
    "affected_count": _INT,
    "affected_reservation_ids": {"type": "array", "items": _UUID},
    "expected_revision": _INT,
    "closure_offer_item_id": _UUID,
    "alternatives": {"type": "array", "items": {"type": "object"}},
    "holds_expire_at": _NINSTANT,
    "answer_due_at": _NINSTANT,
}
_QUEUE = {
    "queue_id": _UUID,
    "queue_display_name": _STR,
    "location_name": _NSTR,
    "timezone": _STR,
    "service_date": {"type": "string", "format": "date"},
    "now_serving_number": _NINT,
    "queue_entry_id": _UUID,
    "ticket_number": _INT,
    # Waiting-room screen: the queue's letter(s) and the code the room shows («B7»).
    "display_code": _NSTR,
    "ticket_code": _NSTR,
    "present": _BOOL,
    "ahead_total": _INT,
    "ahead_on_site": _INT,
    "earliest_at": _NINSTANT,
    "latest_at": _NINSTANT,
    "likely_at": _NINSTANT,
    "recommended_arrival_at": _NINSTANT,
    "estimate_basis": _NSTR,
}
_PAYMENT = {
    "receivable_id": _UUID,
    "concept": _STR,
    "amount": {"type": "string", "pattern": "^[0-9]+\\.[0-9]{2}$"},
    "currency": {"type": "string", "pattern": "^[A-Z]{3}$"},
    "due_date": {"type": "string", "format": "date"},
    "payment_url": _NSTR,
    "patient_name": _NSTR,
    "timezone": _STR,
}


def _schema(properties: Mapping[str, object], required: tuple[str, ...]) -> dict[str, object]:
    return {
        "type": "object",
        "additionalProperties": True,
        "required": list(required),
        "properties": properties,
    }


def _spec(
    key: str,
    category: PurposeCategory,
    priority: int,
    description: str,
    schema: dict[str, object],
    *,
    reply: ReplyKind | None = None,
    quiet: QuietHoursBehavior = QuietHoursBehavior.SHIFT,
    default_channels: tuple[str, ...] = _SENTINEL,
) -> PurposeSpec:
    frozen = cast(MappingProxyType[str, object], _freeze(schema))
    return PurposeSpec(
        key=key,
        category=category,
        priority=priority,
        default_channels=default_channels,
        allowed_channels=ALL_CHANNELS,
        replyable=reply is not None,
        reply_kind=reply,
        quiet_hours=quiet,
        description=description,
        render_context=frozen,
    )


_T = PurposeCategory.TRANSACTIONAL
_R = PurposeCategory.REMINDERS
_B = PurposeCategory.BILLING
_ALWAYS = QuietHoursBehavior.ALWAYS_SHIFT
_EXPIRE = QuietHoursBehavior.EXPIRE
_RES = ReplyKind.RESERVATION
_LIFECYCLE_REQUIRED = ("reservation_id", "start_at", "end_at")
_QUEUE_REQUIRED = ("queue_id", "queue_entry_id")
_PAYMENT_REQUIRED = ("receivable_id", "concept", "amount", "currency", "due_date")

PURPOSE_CATALOG: Final[tuple[PurposeSpec, ...]] = (
    _spec(
        "appointment_confirmation",
        _T,
        35,
        "An appointment was booked (sent at booking).",
        _schema(_LIFECYCLE, _LIFECYCLE_REQUIRED),
        reply=_RES,
    ),
    _spec(
        "appointment_reminder",
        _R,
        30,
        "Reminder before an appointment (per-service minutes before).",
        _schema({**_LIFECYCLE, "minutes_before": _INT}, (*_LIFECYCLE_REQUIRED, "minutes_before")),
        reply=_RES,
    ),
    _spec(
        "attendance_confirmation_request",
        _R,
        30,
        "Asks whether the patient will attend (per-service lead time).",
        _schema(_LIFECYCLE, _LIFECYCLE_REQUIRED),
        reply=_RES,
    ),
    _spec(
        "attendance_confirmation_call",
        _R,
        30,
        "Phone call when the attendance question got no reply (voice, optional step; "
        "only for businesses with calls switched on in the engine's delivery settings).",
        _schema(
            {**_LIFECYCLE, "call_after_minutes": _INT},
            (*_LIFECYCLE_REQUIRED, "call_after_minutes"),
        ),
        reply=_RES,
        default_channels=("voice",),
    ),
    _spec(
        "slot_offer_available",
        _T,
        40,
        "A waitlisted patient is offered a freed time (never inside quiet hours: Queue "
        "issues it at the window end when still worth it).",
        _schema(
            {
                "slot_offer_id": _UUID,
                "slot_opportunity_id": _UUID,
                "start_at": _INSTANT,
                "end_at": _INSTANT,
                "expires_at": _INSTANT,
                "timezone": _NSTR,
            },
            ("slot_offer_id", "start_at", "end_at", "expires_at"),
        ),
        quiet=_EXPIRE,
    ),
    _spec(
        "operational_recovery_impact",
        _T,
        20,
        "An operational disruption affects the patient's appointment.",
        _schema({}, ()),
    ),
    _spec(
        "operational_recovery_rescheduled",
        _T,
        20,
        "Operational recovery moved the patient's appointment.",
        _schema({}, ()),
    ),
    _spec(
        "third_party_consent",
        _T,
        35,
        "Asks the holder to consent to an action requested by a third party.",
        _schema({}, ()),
        reply=ReplyKind.CONSENT,
        default_channels=_WHATSAPP,
    ),
    _spec(
        "reservation_changed",
        _T,
        20,
        "The business moved the appointment, closed its day, or offers held times.",
        _schema(_RESERVATION_NOTICE, ("reservation_id", "reason")),
        reply=_RES,
        quiet=_ALWAYS,
    ),
    _spec(
        "reservation_cancelled",
        _T,
        20,
        "The business cancelled the appointment.",
        _schema(_RESERVATION_NOTICE, ("reservation_id", "reason")),
        reply=_RES,
        quiet=_ALWAYS,
    ),
    _spec(
        "follow_up_due",
        _R,
        70,
        "Per-service follow-up recall N days after an attended visit.",
        _schema(
            {
                **_PATIENT_NOTICE,
                "last_visit_at": _INSTANT,
                "follow_up_after_days": _INT,
                "due_at": _INSTANT,
                "restored": _BOOL,
            },
            ("reservation_id", "due_at", "follow_up_after_days"),
        ),
        reply=_RES,
        quiet=_ALWAYS,
    ),
    _spec(
        "queue_turn_approaching",
        _R,
        25,
        "The patient's queue turn is approaching.",
        _schema(_QUEUE, _QUEUE_REQUIRED),
        default_channels=_WHATSAPP,
    ),
    _spec(
        "queue_turn_window_changed",
        _T,
        25,
        "The estimated window of the patient's turn moved.",
        _schema({**_QUEUE, "previous_likely_at": _INSTANT, "direction": _STR}, _QUEUE_REQUIRED),
        default_channels=_WHATSAPP,
    ),
    _spec(
        "queue_turn_next",
        _T,
        15,
        "The patient is next in the queue.",
        _schema(_QUEUE, _QUEUE_REQUIRED),
        default_channels=_WHATSAPP,
    ),
    _spec(
        "queue_called",
        _T,
        10,
        "The patient is being called now.",
        _schema(_QUEUE, _QUEUE_REQUIRED),
        default_channels=_WHATSAPP,
    ),
    _spec(
        "queue_doctor_delayed",
        _T,
        20,
        "The professional has not started yet.",
        _schema(
            {**_QUEUE, "reason": _STR, "opening_at": _NINSTANT, "doctor_usual_start": _NSTR},
            _QUEUE_REQUIRED,
        ),
        default_channels=_WHATSAPP,
    ),
    _spec(
        "queue_day_cancelled",
        _T,
        15,
        "Today's queue was cancelled (closed day).",
        _schema(
            {
                **_QUEUE,
                "closure_kind": _STR,
                "patient_reason": _NSTR,
                "closure_start_at": _INSTANT,
                "closure_end_at": _INSTANT,
            },
            _QUEUE_REQUIRED,
        ),
        default_channels=_WHATSAPP,
    ),
    _spec(
        "queue_hold_return",
        _T,
        10,
        "A patient who stepped out is almost next and should come back.",
        _schema(
            {
                **_QUEUE,
                "recall_hold_id": _UUID,
                "hold_kind": _STR,
                "hold_until_at": _NINSTANT,
                "return_phrase": _STR,
            },
            _QUEUE_REQUIRED,
        ),
        default_channels=_WHATSAPP,
    ),
    _spec(
        "queue_turn_day_before",
        _R,
        30,
        "The day before a turn of a later day: number, session, range; asks «¿viene?» "
        "(a «no» leaves the turn with queue_leave; no answer keeps it).",
        _schema(
            {
                **_QUEUE,
                "expected_revision": _INT,
                "queue_session_id": _NUUID,
                "session_display_name": _NSTR,
                "planned_start_at": _NINSTANT,
                "reported_start_at": _NINSTANT,
                "release_operation": _STR,
            },
            (*_QUEUE_REQUIRED, "ticket_number", "service_date"),
        ),
        reply=ReplyKind.QUEUE_TURN,
        default_channels=_WHATSAPP,
    ),
    _spec(
        "queue_session_delayed",
        _T,
        20,
        "The desk reported that the turn's session starts later (new start, never the "
        "staff's free-text reason).",
        _schema(
            {
                **_QUEUE,
                "expected_revision": _INT,
                "queue_session_id": _NUUID,
                "session_display_name": _NSTR,
                "planned_start_at": _NINSTANT,
                "reported_start_at": _NINSTANT,
            },
            (*_QUEUE_REQUIRED, "reported_start_at"),
        ),
        default_channels=_WHATSAPP,
    ),
    _spec(
        "queue_turn_released",
        _T,
        15,
        "A closed day released the patient's turn (the assistant offers another day).",
        _schema(
            {
                **_QUEUE,
                "queue_session_id": _NUUID,
                "session_display_name": _NSTR,
                "closure_kind": _STR,
                "patient_reason": _NSTR,
                "closure_start_at": _INSTANT,
                "closure_end_at": _INSTANT,
            },
            (*_QUEUE_REQUIRED, "closure_kind"),
        ),
        default_channels=_WHATSAPP,
    ),
    # Owner decision 2026-11-30: one blame-free message the same day after «no vino»,
    # offering another day (never on a closed day, never twice for the same visit). The
    # reply is linked to the turn / appointment so the assistant offers the days with room.
    # Never inside quiet hours (``expire``, migration 0063): after 21:00 it is useless.
    _spec(
        "queue_turn_no_show",
        _T,
        45,
        "The desk marked the called turn as «no vino»; one message the same day offers "
        "another day (never on a closed day, never inside quiet hours, once per turn).",
        _schema(
            {
                **_QUEUE,
                "queue_session_id": _NUUID,
                "session_display_name": _NSTR,
            },
            (*_QUEUE_REQUIRED, "ticket_number", "service_date"),
        ),
        reply=ReplyKind.QUEUE_TURN,
        quiet=_EXPIRE,
        default_channels=_WHATSAPP,
    ),
    _spec(
        "appointment_no_show",
        _T,
        45,
        "The appointment was recorded as a no-show; one message the same day offers another "
        "date (never inside a closed day, never inside quiet hours, once per appointment).",
        _schema(
            {**_PATIENT_NOTICE, "revision": _INT, "start_at": _INSTANT, "end_at": _INSTANT},
            ("reservation_id", "start_at"),
        ),
        reply=_RES,
        quiet=_EXPIRE,
        default_channels=_WHATSAPP,
    ),
    _spec(
        "payment_due_soon",
        _B,
        60,
        "A payment falls due in a few days.",
        _schema(_PAYMENT, _PAYMENT_REQUIRED),
        reply=ReplyKind.PAYMENT,
    ),
    _spec(
        "payment_due_today",
        _B,
        55,
        "A payment falls due today.",
        _schema(_PAYMENT, _PAYMENT_REQUIRED),
        reply=ReplyKind.PAYMENT,
    ),
    _spec(
        "payment_overdue",
        _B,
        50,
        "A payment is overdue.",
        _schema(_PAYMENT, _PAYMENT_REQUIRED),
        reply=ReplyKind.PAYMENT,
    ),
)

PURPOSES_BY_KEY: Final[MappingProxyType[str, PurposeSpec]] = MappingProxyType(
    {spec.key: spec for spec in PURPOSE_CATALOG}
)
if len(PURPOSES_BY_KEY) != len(PURPOSE_CATALOG):
    raise RuntimeError("duplicate purpose key in the notification purpose catalog")

# Every catalog purpose is an organization channel-policy purpose (patient-facing).
CATALOG_PURPOSE_KEYS: Final = frozenset(PURPOSES_BY_KEY)
ALWAYS_SHIFT_PURPOSE_KEYS: Final = frozenset(
    spec.key for spec in PURPOSE_CATALOG if spec.quiet_hours is QuietHoursBehavior.ALWAYS_SHIFT
)
EXPIRE_IN_QUIET_HOURS_PURPOSE_KEYS: Final = frozenset(
    spec.key for spec in PURPOSE_CATALOG if spec.quiet_hours is QuietHoursBehavior.EXPIRE
)
BILLING_PURPOSE_KEYS: Final = frozenset(
    spec.key for spec in PURPOSE_CATALOG if spec.category is PurposeCategory.BILLING
)


def catalog_contract() -> dict[str, object]:
    """The committed contract document (``docs/contracts/notification-purposes.json``)."""

    return {
        "schema_version": 1,
        "owner": "request-engine/communications",
        "description": (
            "Notification purposes the engine creates. Generated from "
            "request_engine.modules.communications.domain.purpose_catalog; do not edit."
        ),
        "purposes": [spec.as_contract() for spec in PURPOSE_CATALOG],
    }
