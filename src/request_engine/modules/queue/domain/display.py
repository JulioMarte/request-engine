"""What a waiting-room screen may show of a queue (owner decision 2026-11-26).

``request-engine-app/docs/planes/pantalla-de-sala-de-espera.md`` §4, §5 and §13.4:

* the **ticket code** is the queue's letter(s) plus the existing number, without zeros
  («B7»), or the bare number when the queue has no letter;
* the **short name** («Rosa P.») is shown only when the business chose it for the queue;
  it is computed here so the screen never receives a full name. A name that carries a
  digit (a phone number saved as the name) yields nothing.

Pure values and rules; no I/O.
"""

import re
from dataclasses import dataclass
from enum import StrEnum

DISPLAY_CODE_PATTERN = re.compile(r"^[A-Z]{1,2}$")
ROOM_LABEL_MAX = 40
CALLED_LIMIT = 5
NEXT_LIMIT = 5

# Lower-case particles of Spanish surnames and compound given names («de la», «del»).
_PARTICLES = frozenset({"de", "del", "la", "las", "los", "y", "da", "do", "dos", "van", "von"})


class TicketNumbering(StrEnum):
    PER_SESSION = "per_session"
    PER_DAY = "per_day"


class DisplayNames(StrEnum):
    NONE = "none"
    SHORT = "short"


class DisplaySettingsInvalid(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True, slots=True)
class QueueDisplaySettings:
    """Normalized screen settings of one queue; construct with ``display_settings``."""

    display_code: str | None
    room_label: str | None
    ticket_numbering: TicketNumbering
    display_names: DisplayNames


def display_settings(
    *,
    display_code: str | None,
    room_label: str | None,
    ticket_numbering: str,
    display_names: str,
) -> QueueDisplaySettings:
    """Validate and normalize; an empty room label means «not shown» (``None``)."""

    if display_code is not None and DISPLAY_CODE_PATTERN.fullmatch(display_code) is None:
        raise DisplaySettingsInvalid("display_code", "display_code must be 1-2 capital letters")
    label = room_label.strip() if room_label is not None else None
    if label is not None and len(label) > ROOM_LABEL_MAX:
        raise DisplaySettingsInvalid("room_label", "room_label must be at most 40 characters")
    try:
        numbering = TicketNumbering(ticket_numbering)
        names = DisplayNames(display_names)
    except ValueError as exc:
        raise DisplaySettingsInvalid("ticket_numbering_or_display_names", str(exc)) from None
    return QueueDisplaySettings(
        display_code=display_code,
        room_label=label or None,
        ticket_numbering=numbering,
        display_names=names,
    )


def ticket_code(display_code: str | None, ticket_number: int) -> str:
    """«B7» with a code, «7» without one."""

    return f"{display_code or ''}{ticket_number}"


def short_name(display_name: str) -> str | None:
    """First given name plus the first letter of the first surname: «Rosa P.».

    Dominican names usually carry two given names and two surnames, so with four or more
    words the first surname is the third; with two or three it is the second. Particles
    («de», «del», «la») are skipped. A single word is shown alone. Any digit, or nothing
    left, yields ``None``: a phone number saved as the name must never reach a screen.
    """

    if any(character.isdigit() for character in display_name):
        return None
    words = [
        word
        for word in re.split(r"\s+", display_name.strip())
        if word and word.casefold() not in _PARTICLES and any(c.isalpha() for c in word)
    ]
    if not words:
        return None
    given = words[0].strip(".,;:()\"'")
    if len(words) == 1:
        return given
    surname = words[2] if len(words) >= 4 else words[1]
    initial = next(character for character in surname if character.isalpha())
    return f"{given} {initial.upper()}."
