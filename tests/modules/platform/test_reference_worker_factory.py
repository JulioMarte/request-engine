import sys
from collections.abc import Callable, Mapping
from types import ModuleType
from typing import Any, cast
from uuid import uuid4

import pytest

from request_engine.bootstrap import reference_worker_factory
from request_engine.bootstrap import worker as worker_bootstrap
from request_engine.entrypoints.worker.outbox_runtime import (
    RESERVATION_LIFECYCLE_EVENT_TYPES,
    ReservationLifecycleOutboxHandler,
)
from request_engine.modules.communications.adapters.transport import (
    managed_webhook_delivery_provider as managed_webhook,
)
from request_engine.platform.db.session import SessionFactory

PUBLISHER_MODULE = "reference_publisher_deployment"


class _ReminderCommandsDouble:
    def materialize(self, lease: object) -> None:
        del lease


class _CapturedPipeline:
    def __init__(
        self,
        *,
        fenced_internal_handlers: Mapping[str, Callable[..., object]],
        **kwargs: object,
    ) -> None:
        del kwargs
        self.fenced = fenced_internal_handlers


class _PublisherDouble:
    async def publish(self, event: object) -> None:
        del event


def _configure_reference_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REQUEST_ENGINE_WEBHOOK_BASE_URL", "https://transport.example.test/handoff")
    monkeypatch.setenv("REQUEST_ENGINE_WEBHOOK_AUTH_HEADER", "Authorization: Bearer reference-1")
    monkeypatch.setenv(
        "REQUEST_ENGINE_WORKER_DATABASE_URL", "postgresql+asyncpg://worker@db/reference"
    )
    monkeypatch.setenv("REQUEST_ENGINE_APP_DATABASE_URL", "postgresql+asyncpg://app@db/reference")
    monkeypatch.setenv("REQUEST_ENGINE_WORKER_PRINCIPAL_ID", str(uuid4()))
    module = ModuleType(PUBLISHER_MODULE)
    module.create_publisher = lambda: _PublisherDouble()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setenv(
        "REQUEST_ENGINE_OUTBOX_PUBLISHER_FACTORY", f"{PUBLISHER_MODULE}:create_publisher"
    )


def _record_adapter(recorded: dict[str, SessionFactory], name: str) -> Callable[..., object]:
    def capture(*arguments: object, **keywords: object) -> object:
        del keywords
        recorded[name] = cast(SessionFactory, arguments[0])
        return object()

    return capture


@pytest.mark.unit
def test_reference_factory_composes_reservation_lifecycle_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_reference_environment(monkeypatch)
    pipelines: list[_CapturedPipeline] = []
    worker_factories: list[SessionFactory] = []
    domain_factories: list[SessionFactory] = []
    adapter_factories: dict[str, SessionFactory] = {}

    internal: list[Mapping[str, object]] = []

    def capture_pipeline(**kwargs: object) -> _CapturedPipeline:
        internal.append(cast(Mapping[str, object], kwargs["internal_handlers"]))
        pipeline = _CapturedPipeline(
            fenced_internal_handlers=cast(
                Mapping[str, Callable[..., object]],
                kwargs["fenced_internal_handlers"],
            ),
        )
        pipelines.append(pipeline)
        return pipeline

    def capture_outbox_store(factory: SessionFactory) -> object:
        worker_factories.append(factory)
        return object()

    def capture_reminder_commands(factory: SessionFactory) -> _ReminderCommandsDouble:
        domain_factories.append(factory)
        return _ReminderCommandsDouble()

    monkeypatch.setattr(worker_bootstrap, "OutboxPipelineProcessor", capture_pipeline)
    monkeypatch.setattr(worker_bootstrap, "PostgresOutboxWorker", capture_outbox_store)
    monkeypatch.setattr(
        worker_bootstrap, "PostgresReminderOccurrenceCommands", capture_reminder_commands
    )
    adapter_names = (
        "PostgresReservationLifecycleReader",
        "PostgresReservationLifecycleScheduling",
        "PostgresReservationLifecycleNotificationIntent",
        "PostgresReleasedSlotRecovery",
        "PostgresReservationNoticeReader",
        "PostgresPatientNoticeIntent",
    )
    for name in adapter_names:
        monkeypatch.setattr(
            reference_worker_factory, name, _record_adapter(adapter_factories, name)
        )

    reference_worker_factory.create_worker()

    fenced = pipelines[0].fenced
    assert set(fenced) == set(RESERVATION_LIFECYCLE_EVENT_TYPES)
    assert all(
        isinstance(getattr(handler, "__self__", None), ReservationLifecycleOutboxHandler)
        for handler in fenced.values()
    )
    # Patient notices: attendance facts schedule the recall, closures notify; closure
    # offers follow their notice deliveries; queue turn facts re-evaluate turn notices.
    assert set(internal[0]) == {
        "reservation.checked_in.v1",
        "service_session.completed.v1",
        "catalog.location_closed.v1",
        "booking.resource_unavailable.v1",
        "reservation.no_show_recorded.v1",
        "communication.task_completed.v1",
        "communication.task_failed.v1",
        "queue.entry_called.v1",
        "queue.entry_arrived.v1",
        "queue.entry_joined.v1",
        "queue.entry_checked_in.v1",
        "queue.entry_cancelled.v1",
        # F7g: the order or the set-aside turns changed.
        "queue.entry_placed.v1",
        "queue.entry_priority_set.v1",
        "queue.entry_recall_held.v1",
        "queue.entry_recall_released.v1",
        # Owner decision 2026-11-30: «no vino» -> one same-day rebook offer.
        "queue.entry_no_show.v1",
        "queue.entry_returned.v1",
        # ADR 0030: a reported later start and a turn released by a closed day.
        "queue.session_delayed.v1",
        "queue.entry_released.v1",
        # Payment reminders (0036): Communications withdraws pending payment notices.
        "receivable.notices_withdrawn.v1",
        # Audit 2026-12-01: a waitlist offer whose notice was dropped in quiet hours is
        # withdrawn by Queue.
        "communication.notice_dropped_in_quiet_hours.v1",
    }
    # ADR 0030: a closed day tells the appointments AND releases the queue turns; neither
    # handler may replace the other.
    for closure_event in ("catalog.location_closed.v1", "booking.resource_unavailable.v1"):
        assert getattr(internal[0][closure_event], "__name__", None) == "chained"
    assert set(adapter_factories) == set(adapter_names)
    assert set(adapter_factories.values()) == {domain_factories[0]}
    assert domain_factories[0] is not worker_factories[0]


@pytest.mark.unit
def test_reference_factory_composes_both_recovery_delivery_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_reference_environment(monkeypatch)
    # This test verifies the underlying production provider composition, not
    # clone fencing. Open the deployment fence explicitly so the provider is
    # observable without its fail-closed wrapper.
    monkeypatch.setenv("REQUEST_ENGINE_OUTBOUND_FENCED", "false")
    delivery = object()
    identity_runtime = object()
    native_runtime = object()
    captured: dict[str, object] = {}

    def build_delivery(*args: object, **kwargs: object) -> object:
        del args, kwargs
        return delivery

    monkeypatch.setattr(
        reference_worker_factory,
        "build_recovery_secret_delivery",
        build_delivery,
    )

    def build_identity_runtime(
        factory: SessionFactory,
        configured_delivery: object,
    ) -> object:
        del factory, configured_delivery
        return identity_runtime

    def build_native_runtime(
        factory: SessionFactory,
        configured_delivery: object,
    ) -> object:
        del factory, configured_delivery
        return native_runtime

    monkeypatch.setattr(
        reference_worker_factory,
        "build_recovery_delivery_worker",
        build_identity_runtime,
    )
    monkeypatch.setattr(
        reference_worker_factory,
        "build_native_recovery_delivery_worker",
        build_native_runtime,
    )

    def capture_worker_process(**kwargs: Any) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(reference_worker_factory, "build_worker_process", capture_worker_process)

    reference_worker_factory.create_worker()

    assert captured["identity_recovery_delivery"] is identity_runtime
    assert captured["native_recovery_delivery"] is native_runtime
    providers = cast(Mapping[str, object], captured["communication_providers"])
    assert isinstance(providers["webhook"], managed_webhook.ManagedWebhookDeliveryProvider)
    assert captured["platform_configuration_invalidation"] is not None


@pytest.mark.unit
@pytest.mark.parametrize("allowance", [None, "false", "true"])
def test_loopback_http_webhook_requires_the_explicit_development_allowance(
    monkeypatch: pytest.MonkeyPatch, allowance: str | None
) -> None:
    _configure_reference_environment(monkeypatch)
    monkeypatch.setenv("REQUEST_ENGINE_WEBHOOK_BASE_URL", "http://127.0.0.1:3001/engine/v1/x")
    if allowance is None:
        monkeypatch.delenv("REQUEST_ENGINE_WEBHOOK_ALLOW_INSECURE_LOOPBACK", raising=False)
    else:
        monkeypatch.setenv("REQUEST_ENGINE_WEBHOOK_ALLOW_INSECURE_LOOPBACK", allowance)
    if allowance == "true":
        reference_worker_factory.create_worker()
    else:
        with pytest.raises(ValueError, match="https"):
            reference_worker_factory.create_worker()


@pytest.mark.unit
def test_the_development_allowance_rejects_ambiguous_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_reference_environment(monkeypatch)
    monkeypatch.setenv("REQUEST_ENGINE_WEBHOOK_ALLOW_INSECURE_LOOPBACK", "yes")
    with pytest.raises(RuntimeError, match="ALLOW_INSECURE_LOOPBACK"):
        reference_worker_factory.create_worker()
