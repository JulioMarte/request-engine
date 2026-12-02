from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID


class ProviderDeliveryStatus(StrEnum):
    ACCEPTED = "accepted"
    DELIVERED = "delivered"
    FAILED = "failed"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True, slots=True)
class ProviderSendRequest:
    delivery_id: UUID
    communication_task_id: UUID
    provider_key: str
    provider_idempotency_key: str
    channel: str
    destination: str
    # None only for platform deliveries (scope "platform"): no tenant contact point.
    contact_point_id: UUID | None
    template_key: str
    template_version: int
    render_context: dict[str, object]
    attempt_no: int
    expires_at: datetime | None = None
    reconcile_after_seconds: int | None = None
    # Owning tenant. Transports that report outcomes back through the signed
    # provider-event callback need it to select the per-organization callback
    # key; it is a key selector, never callback authority by itself.
    organization_id: UUID | None = None
    # N3: the business's sender for this notice (an apps/channels inbox or connection
    # reference, opaque here): the task's own, else the business's rule for the
    # purpose or its category; None = channels keeps its own rule.
    sender_hint: str | None = None
    # "organization" (a tenant CommunicationTask) or "platform" (ADR 0027: native
    # authentication messages such as auth.sign_in_code; organization_id is None, there is
    # no CommunicationTask row and no signed outcome callback).
    scope: str = "organization"


@dataclass(frozen=True, slots=True)
class ProviderLookupRequest:
    delivery_id: UUID
    communication_task_id: UUID
    provider_key: str
    provider_idempotency_key: str
    provider_message_id: str | None
    provider_configuration_source: str | None = None
    provider_configuration_revision: int | None = None


@dataclass(frozen=True, slots=True)
class ProviderDeliveryResult:
    status: ProviderDeliveryStatus
    provider_message_id: str | None = None
    retryable: bool = False
    result_data: dict[str, object] = field(default_factory=lambda: _empty_result_data())


class CommunicationDeliveryProvider(Protocol):
    async def send(self, request: ProviderSendRequest) -> ProviderDeliveryResult: ...

    async def lookup(self, request: ProviderLookupRequest) -> ProviderDeliveryResult: ...


def _empty_result_data() -> dict[str, object]:
    return {}
