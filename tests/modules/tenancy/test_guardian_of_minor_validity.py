"""A guardianship of a minor ends by itself on the 18th birthday (owner 2026-11-10).

Plausible defects: an off-by-one year, a Feb 29 birth crashing or ending a day late,
an adult (or an unborn) accepted, the birth date accepted for a non-guardian or for a
grant not backed by a witnessed document, or both/neither of the two inputs accepted.
The oracle is written out by hand (calendar dates), never computed by the helper.
"""

from datetime import UTC, date, datetime

import pytest

from request_engine.modules.tenancy.application.commands.party_representations import (
    guardian_valid_until,
    resolve_grant_valid_until,
)
from request_engine.modules.tenancy.application.errors import PartyAuthorityInputInvalid
from request_engine.modules.tenancy.contracts.party_links import (
    PartyRepresentationAuthorityKind as Kind,
)
from request_engine.modules.tenancy.contracts.party_links import (
    PartyRepresentationGrantSource as Source,
)

TODAY = date(2026, 11, 10)


@pytest.mark.parametrize(
    ("birth", "ends"),
    [
        (date(2020, 5, 3), datetime(2038, 5, 3, tzinfo=UTC)),
        (date(2020, 2, 29), datetime(2038, 2, 28, tzinfo=UTC)),
        (date(2008, 11, 11), datetime(2026, 11, 11, tzinfo=UTC)),
        (date(2026, 11, 10), datetime(2044, 11, 10, tzinfo=UTC)),
    ],
)
def test_ends_on_the_eighteenth_birthday(birth: date, ends: datetime) -> None:
    assert guardian_valid_until(birth, today=TODAY) == ends


@pytest.mark.parametrize("birth", [date(2008, 11, 10), date(2000, 1, 1), date(2026, 11, 11)])
def test_adults_and_future_births_are_refused(birth: date) -> None:
    with pytest.raises(PartyAuthorityInputInvalid):
        guardian_valid_until(birth, today=TODAY)


def test_exactly_one_input_and_only_a_witnessed_guardian() -> None:
    explicit = datetime(2030, 1, 1, tzinfo=UTC)
    common = {"today": TODAY}
    assert (
        resolve_grant_valid_until(
            valid_until=explicit,
            minor_birth_date=None,
            authority_kind=Kind.AUTHORIZED_CONTACT,
            grant_source=Source.HOLDER_IN_PERSON,
            **common,
        )
        == explicit
    )
    for kind, source, until in (
        (Kind.GUARDIAN, Source.STAFF_VERIFIED_DOCUMENT, explicit),  # both inputs
        (Kind.AUTHORIZED_CONTACT, Source.STAFF_VERIFIED_DOCUMENT, None),
        (Kind.GUARDIAN, Source.HOLDER_IN_PERSON, None),
    ):
        with pytest.raises(PartyAuthorityInputInvalid):
            resolve_grant_valid_until(
                valid_until=until,
                minor_birth_date=date(2020, 5, 3),
                authority_kind=kind,
                grant_source=source,
                **common,
            )
    with pytest.raises(PartyAuthorityInputInvalid):
        resolve_grant_valid_until(
            valid_until=None,
            minor_birth_date=None,
            authority_kind=Kind.GUARDIAN,
            grant_source=Source.STAFF_VERIFIED_DOCUMENT,
            **common,
        )
