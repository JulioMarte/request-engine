"""Transport parsing of the appointment slot start filters (weekday and local time)."""

from datetime import time

from fastapi import HTTPException, status

from request_engine.modules.booking.domain.slot_filters import SlotStartFilter

LOCAL_TIME_PATTERN = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"


def slot_start_filter(
    weekdays: list[str] | None,
    local_time_from: str | None,
    local_time_to: str | None,
) -> SlotStartFilter | None:
    """Build the filter from repeated or comma-separated weekdays and HH:MM bounds."""

    if not weekdays and local_time_from is None and local_time_to is None:
        return None
    try:
        days = frozenset(
            int(part) for value in weekdays or () for part in value.split(",") if part.strip()
        )
        return SlotStartFilter(
            weekdays=days,
            local_time_from=_parse(local_time_from),
            local_time_to=_parse(local_time_to),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from None


def _parse(value: str | None) -> time | None:
    return time.fromisoformat(value) if value is not None else None
