"""Pure interpretation of persisted transport outcome reports (F7b T1 / FU-2).

A persisted provider event payload is mapped onto fenced delivery finalize
input. The report contributes only its echoed provider idempotency key and
outcome vocabulary; provider/tenant identity never comes from the payload.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID

from request_engine.modules.communications.contracts.delivery import (
    ProviderDeliveryResult,
    ProviderDeliveryStatus,
)

_OUTCOME_STATUSES = {
    "accepted": ProviderDeliveryStatus.ACCEPTED,
    "delivered": ProviderDeliveryStatus.DELIVERED,
    "failed": ProviderDeliveryStatus.FAILED,
}


class MalformedDeliveryOutcomeReport(RuntimeError):
    """A persisted outcome report that is terminally uninterpretable."""

    def __init__(self, error_class: str) -> None:
        self.error_class = error_class
        super().__init__(error_class)


@dataclass(frozen=True, slots=True)
class DeliveryOutcomeReport:
    provider_idempotency_key: str
    result: ProviderDeliveryResult


def interpret_delivery_outcome(payload: object) -> DeliveryOutcomeReport:
    """Map one persisted outcome report payload onto fenced finalize input.

    Resolution authority is the (provider_key, provider_idempotency_key) pair:
    provider_key is taken from the authenticated event lease by the caller, so
    the payload may only echo its idempotency key. A client-sent delivery id is
    never trusted. Anything outside the reported outcome vocabulary is a typed
    interpretation failure, never a guessed state.
    """

    if not isinstance(payload, dict):
        raise MalformedDeliveryOutcomeReport("delivery_outcome_report_not_object")
    report = cast("dict[object, object]", payload)
    dedupe_key = report.get("dedupe_key")
    if not isinstance(dedupe_key, str) or not dedupe_key.strip():
        raise MalformedDeliveryOutcomeReport("delivery_outcome_report_missing_identity")
    raw_status = report.get("status")
    status = _OUTCOME_STATUSES.get(raw_status) if isinstance(raw_status, str) else None
    if status is None:
        raise MalformedDeliveryOutcomeReport("delivery_outcome_report_unknown_status")
    retryable = report.get("retryable", False)
    if not isinstance(retryable, bool):
        raise MalformedDeliveryOutcomeReport("delivery_outcome_report_invalid_retryable")
    message_id = report.get("provider_message_id")
    if message_id is not None and (not isinstance(message_id, str) or not message_id.strip()):
        raise MalformedDeliveryOutcomeReport("delivery_outcome_report_invalid_message_id")
    raw_result_data = report.get("result_data", {})
    if not isinstance(raw_result_data, dict):
        raise MalformedDeliveryOutcomeReport("delivery_outcome_report_invalid_result_data")
    result_data = cast("dict[str, object]", raw_result_data)
    return DeliveryOutcomeReport(
        provider_idempotency_key=dedupe_key,
        result=ProviderDeliveryResult(
            status=status,
            provider_message_id=message_id,
            retryable=retryable,
            result_data=result_data,
        ),
    )


REPLY_RECEIVED_EVENT = "reply_received"
_MAX_MESSAGE_ID = 200


@dataclass(frozen=True, slots=True)
class ReplyReport:
    """apps/channels: the recipient replied to this delivery (N1 reply signal).

    Identity: the delivery's provider idempotency key (``dedupe_key``, as sent in the
    webhook hand-off) or its ``delivery_id``; resolution stays scoped to the tenant and
    provider_key of the authenticated callback, so a foreign id resolves to nothing.
    """

    provider_idempotency_key: str | None
    delivery_id: UUID | None
    received_at: datetime
    provider_message_id: str


def is_reply_report(payload: object) -> bool:
    return (
        isinstance(payload, dict)
        and cast("dict[object, object]", payload).get("event_type") == REPLY_RECEIVED_EVENT
    )


def interpret_reply_report(payload: object) -> ReplyReport:
    """``{event_type: "reply_received", dedupe_key | delivery_id, received_at,
    provider_message_id}``; anything else is a typed interpretation failure."""

    if not isinstance(payload, dict):
        raise MalformedDeliveryOutcomeReport("reply_report_not_object")
    report = cast("dict[object, object]", payload)
    dedupe_key = report.get("dedupe_key")
    raw_delivery = report.get("delivery_id")
    key = dedupe_key if isinstance(dedupe_key, str) and dedupe_key.strip() else None
    delivery_id: UUID | None = None
    if raw_delivery is not None:
        try:
            delivery_id = UUID(str(raw_delivery))
        except ValueError as exc:
            raise MalformedDeliveryOutcomeReport("reply_report_invalid_delivery_id") from exc
    if key is None and delivery_id is None:
        raise MalformedDeliveryOutcomeReport("reply_report_missing_identity")
    message_id = report.get("provider_message_id")
    if (
        not isinstance(message_id, str)
        or not message_id.strip()
        or len(message_id) > _MAX_MESSAGE_ID
    ):
        raise MalformedDeliveryOutcomeReport("reply_report_invalid_message_id")
    raw_received = report.get("received_at")
    try:
        received_at = datetime.fromisoformat(str(raw_received))
    except ValueError as exc:
        raise MalformedDeliveryOutcomeReport("reply_report_invalid_received_at") from exc
    if not isinstance(raw_received, str) or received_at.utcoffset() is None:
        raise MalformedDeliveryOutcomeReport("reply_report_invalid_received_at")
    return ReplyReport(key, delivery_id, received_at, message_id)
