"""Compose platform WhatsApp deliveries of native authentication (ADR 0027).

The message rides the SAME webhook transport as tenant notices (managed configuration over
the bootstrap ``REQUEST_ENGINE_WEBHOOK_BASE_URL`` / ``REQUEST_ENGINE_WEBHOOK_AUTH_HEADER``,
behind the outbound fence) with ``scope = "platform"``, ``organization_id = null`` and
``contact_point_id = null``; ``template_key`` is the purpose.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta

from request_engine.modules.communications.adapters.transport.webhook_delivery_provider import (
    WEBHOOK_PROVIDER_KEY,
)
from request_engine.modules.communications.contracts.delivery import (
    CommunicationDeliveryProvider,
    ProviderDeliveryStatus,
    ProviderSendRequest,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_auth_whatsapp_delivery import (
    AuthWhatsAppDeliveryLease,
    AuthWhatsAppDeliveryProcessor,
    AuthWhatsAppMessage,
    AuthWhatsAppSendResult,
    AuthWhatsAppSendStatus,
    PostgresAuthWhatsAppDeliveryLeaseStore,
)
from request_engine.platform.security.native_sign_in_code import SignInCodeKey
from request_engine.platform.worker.runtime import FencedWorkerRuntime, WorkerRuntimeConfig

PLATFORM_DELIVERY_SCOPE = "platform"
WHATSAPP_CHANNEL = "whatsapp"
TEMPLATE_VERSION = 1
# A code is useful for five minutes: short retries inside that window.
_RETRY_BASE = timedelta(seconds=2)
_RETRY_CAP = timedelta(seconds=30)


class WebhookAuthWhatsAppMessenger:
    """Adapter: platform message -> the Communications webhook handoff."""

    def __init__(self, provider: CommunicationDeliveryProvider) -> None:
        self._provider = provider

    async def send(self, message: AuthWhatsAppMessage) -> AuthWhatsAppSendResult:
        result = await self._provider.send(
            ProviderSendRequest(
                delivery_id=message.delivery_id,
                communication_task_id=message.delivery_id,
                provider_key=WEBHOOK_PROVIDER_KEY,
                provider_idempotency_key=message.dedupe_key,
                channel=WHATSAPP_CHANNEL,
                destination=message.destination,
                contact_point_id=None,
                template_key=message.purpose,
                template_version=TEMPLATE_VERSION,
                render_context={
                    **message.values,
                    "purpose": message.purpose,
                    "scope": PLATFORM_DELIVERY_SCOPE,
                },
                attempt_no=message.attempt_no,
                expires_at=message.expires_at,
                organization_id=None,
                scope=PLATFORM_DELIVERY_SCOPE,
            )
        )
        remote = result.result_data.get("remote_status")
        remote_error = result.result_data.get("remote_error_code")
        if result.status is ProviderDeliveryStatus.ACCEPTED and remote != "failed":
            return AuthWhatsAppSendResult(
                status=AuthWhatsAppSendStatus.ACCEPTED,
                provider_message_id=result.provider_message_id,
            )
        if result.status is ProviderDeliveryStatus.ACCEPTED or not result.retryable:
            return AuthWhatsAppSendResult(
                status=AuthWhatsAppSendStatus.FAILED,
                provider_message_id=result.provider_message_id,
                error_class=(
                    f"channels_{remote_error}"
                    if isinstance(remote_error, str)
                    else "provider_failed"
                ),
            )
        error = result.result_data.get("error_class")
        return AuthWhatsAppSendResult(
            status=AuthWhatsAppSendStatus.RETRY,
            error_class=error if isinstance(error, str) else "provider_retryable",
        )


def build_native_auth_whatsapp_delivery_worker(
    worker_session_factory: SessionFactory,
    providers: Mapping[str, CommunicationDeliveryProvider],
    key: SignInCodeKey,
    *,
    config: WorkerRuntimeConfig | None = None,
) -> FencedWorkerRuntime[AuthWhatsAppDeliveryLease] | None:
    """None when no webhook transport is configured (codes are then never delivered)."""

    provider = providers.get(WEBHOOK_PROVIDER_KEY)
    if provider is None:
        return None
    store = PostgresAuthWhatsAppDeliveryLeaseStore(worker_session_factory)
    return FencedWorkerRuntime(
        store,
        AuthWhatsAppDeliveryProcessor(store, WebhookAuthWhatsAppMessenger(provider), key=key),
        config=config or WorkerRuntimeConfig(retry_base=_RETRY_BASE, retry_cap=_RETRY_CAP),
    )
