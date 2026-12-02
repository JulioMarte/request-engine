"""What a waiting-room screen may show (owner decision 2026-11-26, plan §4-§5, §13.4).

Protected risk: the screen leaks personal data (a full name, a phone saved as the name)
or shows a code the patient was not told; invalid settings reach the database.

Plausible defects that must turn this red: the short name keeps the second given name
or the whole surname; a four-word Dominican name abbreviated with the second given name
instead of the first surname; a particle («de») taken as the surname; a phone number
saved as the name shown on the screen; a code padded with zeros («B07») or a missing
code rendered as «None7»; lower-case or three-letter codes accepted; a 41-character
room accepted; an empty room label stored instead of «not shown».

Oracle: literal expected strings written by hand.
"""

import pytest

from request_engine.modules.queue.domain.display import (
    DisplayNames,
    DisplaySettingsInvalid,
    TicketNumbering,
    display_settings,
    short_name,
    ticket_code,
)


@pytest.mark.parametrize(
    ("full", "expected"),
    [
        ("Rosa Pérez", "Rosa P."),
        ("Rosa Pérez Gómez", "Rosa P."),
        ("Rosa María Pérez Gómez", "Rosa P."),
        ("ana lucía de la cruz martínez", "ana C."),
        ("Juan", "Juan"),
        ("  Pedro   Almonte  ", "Pedro A."),
        ("+1 809 555 0111", None),
        ("Cliente 8095550111", None),
        ("   ", None),
    ],
)
def test_short_name_is_first_given_name_and_first_surname_initial(
    full: str, expected: str | None
) -> None:
    assert short_name(full) == expected


def test_ticket_code_is_letters_and_number_without_padding() -> None:
    assert ticket_code("B", 7) == "B7"
    assert ticket_code("LB", 12) == "LB12"
    assert ticket_code(None, 7) == "7"


def test_settings_validation_and_normalization() -> None:
    settings = display_settings(
        display_code="B",
        room_label="  Consultorio 3 ",
        ticket_numbering="per_day",
        display_names="short",
    )
    assert settings.display_code == "B"
    assert settings.room_label == "Consultorio 3"
    assert settings.ticket_numbering is TicketNumbering.PER_DAY
    assert settings.display_names is DisplayNames.SHORT
    assert (
        display_settings(
            display_code=None,
            room_label="   ",
            ticket_numbering="per_session",
            display_names="none",
        ).room_label
        is None
    )
    for code in ("b", "ABC", "B1", ""):
        with pytest.raises(DisplaySettingsInvalid):
            display_settings(
                display_code=code,
                room_label=None,
                ticket_numbering="per_session",
                display_names="none",
            )
    with pytest.raises(DisplaySettingsInvalid):
        display_settings(
            display_code=None,
            room_label="x" * 41,
            ticket_numbering="per_session",
            display_names="none",
        )
    with pytest.raises(DisplaySettingsInvalid):
        display_settings(
            display_code=None, room_label=None, ticket_numbering="weekly", display_names="none"
        )
