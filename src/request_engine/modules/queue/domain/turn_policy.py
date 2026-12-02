"""Owner policy of a service queue's turns (design ``fila`` §3.6).

A queue without a stored policy row uses ``OWNER_DEFAULT_TURN_POLICY``: the owner's
decisions of 2026-11-10 and 2026-11-11, configurable later per business through
``queue_service_policy_update`` (capability ``queue.configure_policy``):

* remote turns open at the clinic's opening time (``remote_open_at = None``);
* 30 % of the day's turns are reserved for walk-ins (applies against ``daily_cap``);
* patients with an appointment go first once their hour has come, the rest by number
  (``ordering = appointment_first``);
* a patient absent when called keeps their place and enters on arrival
  (``missed_turn = keep_place``);
* «ya casi le toca» when 2 present patients remain ahead or the likely call is within
  60 minutes («venga una hora antes», owner 2026-11-17; was 45);
* at most 4 automatic notices per turn and day;
* at most 2 turns per WhatsApp number and day;
* a visitor (visitador médico) is seen after every 3 patients
  (``visitor_every_n_patients``; 0 = after every patient), F7g;
* turns for later days (ADR 0030): ``advance_days`` (0 = today only). A queue without a
  stored policy uses its ``service_queues.default_advance_days`` (0 for queues that
  existed before 2026-11-14, 7 for queues created since);
* the day-before notice («mañana es el número 12… ¿viene?») at ``day_before_notice_at``
  local time (16:00 by default; ``None`` = off);
* the owner's rough minutes per patient (``minutes_per_patient``, 2026-11-17, asked in the
  guided setup as «más o menos cuánto tarda con cada paciente»): the estimator's starting
  point until the queue's own calls replace it (``None`` = not said: the service's
  configured duration, else the general average);
* whether the doctor receives visitadores médicos (``receives_visitors``) and about how
  long each one takes (``visitor_minutes``): read by the owner's assistant and the panel;
  the order still interleaves every ``visitor`` turn the desk marks;
* when visitors are received (``visitor_slot``, 2026-11-17): ``between`` patients (one every
  ``visitor_every_n_patients``, the default), all at the ``start`` before the patients, or
  all at the ``end`` after them.
"""

from dataclasses import dataclass
from datetime import time
from enum import StrEnum

DEFAULT_DAY_BEFORE_NOTICE_AT = time(16, 0)
MAX_ADVANCE_DAYS = 60


class TurnOrdering(StrEnum):
    ARRIVAL = "arrival"
    APPOINTMENT_FIRST = "appointment_first"


class VisitorSlot(StrEnum):
    BETWEEN = "between"
    START = "start"
    END = "end"


class MissedTurn(StrEnum):
    KEEP_PLACE = "keep_place"
    LOSE_PLACE = "lose_place"


@dataclass(frozen=True, slots=True)
class QueueTurnPolicy:
    ordering: TurnOrdering = TurnOrdering.APPOINTMENT_FIRST
    remote_tickets: bool = True
    remote_open_at: time | None = None
    on_site_reserved_percent: int = 30
    daily_cap: int | None = None
    max_tickets_per_contact_per_day: int = 2
    missed_turn: MissedTurn = MissedTurn.KEEP_PLACE
    approaching_ahead_present: int = 2
    approaching_lead_minutes: int = 60
    max_auto_notices_per_ticket: int = 4
    visitor_every_n_patients: int = 3
    advance_days: int = 0
    day_before_notice_at: time | None = DEFAULT_DAY_BEFORE_NOTICE_AT
    minutes_per_patient: int | None = None
    receives_visitors: bool = True
    visitor_minutes: int | None = None
    visitor_slot: VisitorSlot = VisitorSlot.BETWEEN

    def __post_init__(self) -> None:
        if not 0 <= self.on_site_reserved_percent <= 100:
            raise ValueError("on_site_reserved_percent must be between 0 and 100")
        if self.daily_cap is not None and self.daily_cap <= 0:
            raise ValueError("daily_cap must be positive")
        if not 1 <= self.max_tickets_per_contact_per_day <= 10:
            raise ValueError("max_tickets_per_contact_per_day must be between 1 and 10")
        if not 1 <= self.approaching_ahead_present <= 10:
            raise ValueError("approaching_ahead_present must be between 1 and 10")
        if not 5 <= self.approaching_lead_minutes <= 240:
            raise ValueError("approaching_lead_minutes must be between 5 and 240")
        if not 0 <= self.max_auto_notices_per_ticket <= 10:
            raise ValueError("max_auto_notices_per_ticket must be between 0 and 10")
        if not 0 <= self.visitor_every_n_patients <= 20:
            raise ValueError("visitor_every_n_patients must be between 0 and 20")
        if not 0 <= self.advance_days <= MAX_ADVANCE_DAYS:
            raise ValueError(f"advance_days must be between 0 and {MAX_ADVANCE_DAYS}")
        if self.minutes_per_patient is not None and not 3 <= self.minutes_per_patient <= 240:
            raise ValueError("minutes_per_patient must be between 3 and 240")
        if self.visitor_minutes is not None and not 1 <= self.visitor_minutes <= 120:
            raise ValueError("visitor_minutes must be between 1 and 120")

    def remote_cap(self) -> int | None:
        """Remote turns allowed per day: the daily cap minus the walk-in reserve."""

        if self.daily_cap is None:
            return None
        return (self.daily_cap * (100 - self.on_site_reserved_percent)) // 100


OWNER_DEFAULT_TURN_POLICY = QueueTurnPolicy()


@dataclass(frozen=True, slots=True)
class StoredTurnPolicy:
    policy: QueueTurnPolicy
    revision: int  # 0 = no stored row: the owner defaults apply
