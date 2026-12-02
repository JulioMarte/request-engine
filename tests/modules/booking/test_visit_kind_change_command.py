"""Transport and application guards of ``appointments_change_visit_kind``.

Plausible defects: an unknown kind (or a body that smuggles another field such as a new
subject) reaching the authoritative command; a command without an idempotency key or with
a non-positive revision or an untrimmed reason reaching the adapter.
"""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from request_engine.modules.booking.api.visit_kind_change_routes import ChangeVisitKindBody
from request_engine.modules.booking.application.commands.change_reservation_visit_kind import (
    ChangeReservationVisitKindCommand,
    change_reservation_visit_kind,
)
from request_engine.modules.booking.contracts.appointments import (
    AttendanceStatus,
    Reservation,
    ReservationStatus,
)

pytestmark = [pytest.mark.unit, pytest.mark.contract]


class _RecordingHandler:
    def __init__(self) -> None:
        self.commands: list[ChangeReservationVisitKindCommand] = []

    async def change_reservation_visit_kind(
        self, command: ChangeReservationVisitKindCommand
    ) -> Reservation:
        self.commands.append(command)
        now = datetime(2030, 1, 7, 13, tzinfo=UTC)
        return Reservation(
            id=command.reservation_id,
            offering_version_id=uuid4(),
            subject_party_id=uuid4(),
            location_id=None,
            start_at=now,
            end_at=now,
            status=ReservationStatus.CONFIRMED,
            revision=command.expected_revision + 1,
            attendance_status=AttendanceStatus.PENDING,
            visit_kind=command.visit_kind,
        )


def _command(**overrides: object) -> ChangeReservationVisitKindCommand:
    values: dict[str, object] = {
        "organization_id": uuid4(),
        "principal_id": uuid4(),
        "reservation_id": uuid4(),
        "visit_kind": "medical_visitor",
        "expected_revision": 3,
        "idempotency_key": "key-1",
        "reason": None,
    }
    values.update(overrides)
    return ChangeReservationVisitKindCommand(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "body",
    [
        {"visit_kind": "doctor", "expected_revision": 1},
        {"visit_kind": "medical_visitor", "expected_revision": 0},
        {"visit_kind": "medical_visitor"},
        {"expected_revision": 1},
        {"visit_kind": "patient", "expected_revision": 1, "reason": ""},
        {"visit_kind": "patient", "expected_revision": 1, "reason": "x" * 251},
        {"visit_kind": "patient", "expected_revision": 1, "subject_party_id": str(uuid4())},
    ],
)
def test_body_refuses_unknown_kinds_missing_fields_and_extra_fields(body: object) -> None:
    with pytest.raises(ValidationError):
        ChangeVisitKindBody.model_validate(body)


def test_body_accepts_both_kinds() -> None:
    for kind in ("patient", "medical_visitor"):
        assert (
            ChangeVisitKindBody.model_validate(
                {"visit_kind": kind, "expected_revision": 1}
            ).visit_kind
            == kind
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"idempotency_key": ""},
        {"expected_revision": 0},
        {"visit_kind": "doctor"},
        {"reason": " padded "},
        {"reason": "x" * 251},
    ],
)
async def test_invalid_commands_never_reach_the_adapter(overrides: dict[str, object]) -> None:
    handler = _RecordingHandler()
    with pytest.raises(ValueError):
        await change_reservation_visit_kind(handler, _command(**overrides))
    assert handler.commands == []


@pytest.mark.asyncio
async def test_a_valid_command_reaches_the_adapter_unchanged() -> None:
    handler = _RecordingHandler()
    command = _command(reason="Es visitador")
    reservation = await change_reservation_visit_kind(handler, command)
    assert handler.commands == [command]
    assert reservation.visit_kind == "medical_visitor"
