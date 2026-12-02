"""Patient reason codes are a closed vocabulary admitted only where a notice follows.

Protected guarantee: INV-PATIENT-NOTICE-001 (render contexts never carry free text).
Plausible defects: a free-text ``patient_reason`` admitted by an application command;
a reason accepted on an exception that produces no patient notice (``available`` or
deactivation), where it would be silently dropped; the published vocabulary drifting
from the transport enum.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from uuid import uuid4

import pytest
from pydantic import ValidationError

from request_engine.modules.booking.api.models import CancelReservationBody
from request_engine.modules.booking.application.commands.cancel_reservation import (
    CancelReservationCommand,
    cancel_reservation,
)
from request_engine.modules.booking.application.commands.set_resource_schedule_exception import (
    SetResourceScheduleExceptionCommand,
    set_resource_schedule_exception,
)
from request_engine.modules.catalog.application.commands.declare_organization_holidays import (
    DeclareOrganizationHolidaysCommand,
    OrganizationHolidayInput,
    declare_organization_holidays,
)
from request_engine.modules.catalog.application.commands.set_location_hours_exception import (
    SetLocationHoursExceptionCommand,
    set_location_hours_exception,
)
from request_engine.modules.catalog.application.errors import CatalogInvalidInput
from request_engine.modules.catalog.contracts.patient_reasons import PATIENT_REASON_CODES

START = datetime(2030, 1, 7, 13, 0, tzinfo=UTC)


class _Reached(Exception):
    """The handler was reached: validation admitted the command."""


class _Handler:
    async def set_location_hours_exception(self, command: object) -> Any:
        raise _Reached

    async def set_resource_schedule_exception(self, command: object) -> Any:
        raise _Reached

    async def declare_organization_holidays(self, command: object) -> Any:
        raise _Reached

    async def cancel_reservation(self, command: object) -> Any:
        raise _Reached


def _location(**overrides: object) -> SetLocationHoursExceptionCommand:
    values: dict[str, object] = {
        "organization_id": uuid4(),
        "principal_id": uuid4(),
        "authority_party_id": uuid4(),
        "location_id": uuid4(),
        "start_at": START,
        "end_at": START + timedelta(hours=8),
        "exception_kind": "unavailable",
        "expected_operational_revision": 1,
        "idempotency_key": "k",
    }
    values.update(overrides)
    return SetLocationHoursExceptionCommand(**cast(Any, values))


def _resource(**overrides: object) -> SetResourceScheduleExceptionCommand:
    values: dict[str, object] = {
        "organization_id": uuid4(),
        "principal_id": uuid4(),
        "authority_party_id": uuid4(),
        "resource_id": uuid4(),
        "start_at": START,
        "end_at": START + timedelta(hours=8),
        "exception_kind": "unavailable",
        "expected_resource_availability_revision": 1,
        "idempotency_key": "k",
    }
    values.update(overrides)
    return SetResourceScheduleExceptionCommand(**cast(Any, values))


def test_vocabulary_is_the_documented_closed_list() -> None:
    assert {
        "doctor_unavailable",
        "emergency",
        "illness",
        "holiday",
        "facility_issue",
        "schedule_change",
    } == PATIENT_REASON_CODES


@pytest.mark.asyncio
async def test_location_exception_admits_a_code_only_for_an_active_closure() -> None:
    with pytest.raises(_Reached):
        await set_location_hours_exception(_Handler(), _location(patient_reason="holiday"))
    for overrides in (
        {"patient_reason": "the doctor is sick"},
        {"patient_reason": "holiday", "exception_kind": "available"},
        {"patient_reason": "holiday", "active": False},
    ):
        with pytest.raises(CatalogInvalidInput):
            await set_location_hours_exception(_Handler(), _location(**overrides))


@pytest.mark.asyncio
async def test_resource_exception_admits_a_code_only_for_an_active_block() -> None:
    with pytest.raises(_Reached):
        await set_resource_schedule_exception(_Handler(), _resource(patient_reason="illness"))
    for overrides in (
        {"patient_reason": "illness: flu"},
        {"patient_reason": "illness", "exception_kind": "available"},
        {"patient_reason": "illness", "active": False},
    ):
        with pytest.raises(ValueError):
            await set_resource_schedule_exception(_Handler(), _resource(**overrides))


@pytest.mark.asyncio
async def test_holiday_and_cancel_reject_free_text_codes() -> None:
    holiday = DeclareOrganizationHolidaysCommand(
        organization_id=uuid4(),
        principal_id=uuid4(),
        authority_party_id=uuid4(),
        holidays=(
            OrganizationHolidayInput(date=date(2030, 1, 7), patient_reason=cast(Any, "fiesta")),
        ),
        idempotency_key="k",
    )
    with pytest.raises(CatalogInvalidInput):
        await declare_organization_holidays(_Handler(), holiday)
    cancel = CancelReservationCommand(
        organization_id=uuid4(),
        principal_id=uuid4(),
        reservation_id=uuid4(),
        idempotency_key="k",
        expected_revision=1,
        patient_reason=cast(Any, "doctor at a wedding"),
    )
    with pytest.raises(ValueError):
        await cancel_reservation(_Handler(), cancel)


def test_transport_enum_matches_the_vocabulary() -> None:
    schema = CancelReservationBody.model_json_schema()
    options = schema["properties"]["patient_reason"]["anyOf"]
    enum = next(option["enum"] for option in options if "enum" in option)
    assert set(enum) == PATIENT_REASON_CODES
    with pytest.raises(ValidationError):
        CancelReservationBody.model_validate({"expected_revision": 1, "patient_reason": "x"})
