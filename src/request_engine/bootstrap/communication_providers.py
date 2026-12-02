from collections.abc import Mapping

from request_engine.entrypoints.worker.provider_event_router import (
    ProviderEventHandler,
    ProviderEventKey,
)
from request_engine.modules.communications.adapters.transport import (
    managed_webhook_delivery_provider as managed_webhook,
)
from request_engine.modules.communications.adapters.transport import (
    webhook_delivery_provider as webhook,
)
from request_engine.modules.communications.adapters.worker.delivery_outcome_events import (
    DeliveryOutcomeEventHandler,
)
from request_engine.modules.communications.contracts.delivery import (
    CommunicationDeliveryProvider,
)
from request_engine.modules.platform_configuration.contracts.runtime import (
    ActiveWebhookConfigurationResolver,
)
from request_engine.platform.db.session import SessionFactory

WEBHOOK_PROVIDER_CONNECTION_KEY = "primary"
# Every (provider_key, connection_key) with a registered ProviderEvent handler
# is exactly the set the HTTP callback authenticator may accept: a callback for
# a connection without a handler is never admitted.
PROVIDER_CALLBACK_CONNECTIONS: frozenset[ProviderEventKey] = frozenset(
    {(webhook.WEBHOOK_PROVIDER_KEY, WEBHOOK_PROVIDER_CONNECTION_KEY)}
)


def build_communication_delivery_providers(
    *,
    webhook_base_url: str | None = None,
    webhook_auth_header: tuple[str, str] | None = None,
    managed_webhook_resolver: ActiveWebhookConfigurationResolver | None = None,
    webhook_allow_insecure_loopback: bool = False,
) -> Mapping[str, CommunicationDeliveryProvider]:
    """Compose Communications transports with managed-over-bootstrap precedence.

    ``webhook_allow_insecure_loopback`` (development only, off by default) lets the
    bootstrap webhook URL be ``http://localhost|127.0.0.1|[::1]``; every other http URL
    is still refused and API-managed webhook configuration keeps requiring https.
    """

    if webhook_auth_header is not None and not webhook_base_url:
        raise ValueError("webhook auth header requires a bootstrap webhook URL")

    bootstrap = (
        webhook.WebhookDeliveryProvider(
            webhook_base_url,
            auth_header=webhook_auth_header,
            allow_insecure_loopback=webhook_allow_insecure_loopback,
        )
        if webhook_base_url
        else None
    )
    if managed_webhook_resolver is not None:
        return {
            webhook.WEBHOOK_PROVIDER_KEY: managed_webhook.ManagedWebhookDeliveryProvider(
                resolver=managed_webhook_resolver,
                fallback=bootstrap,
            )
        }
    if bootstrap is None:
        return {}
    return {webhook.WEBHOOK_PROVIDER_KEY: bootstrap}


def build_communication_provider_event_handlers(
    session_factory: SessionFactory,
) -> Mapping[ProviderEventKey, ProviderEventHandler]:
    """Composition wiring for inbound transport outcome reports.

    The connection key must match the deployment's authenticated callback
    adapter for the webhook transport; unmatched reports fail loud instead of
    being silently dropped.
    """

    handler = DeliveryOutcomeEventHandler(session_factory)
    return dict.fromkeys(PROVIDER_CALLBACK_CONNECTIONS, handler)
