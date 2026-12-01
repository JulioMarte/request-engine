from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from request_engine.bootstrap.recovery_sweep import build_recovery_sweep
from request_engine.bootstrap.recovery_worker import build_recovery_assessment_handler
from request_engine.bootstrap.scheduled_worker import build_scheduled_action_router
from request_engine.entrypoints.worker.app import WorkerProcess, WorkerRuntime
from request_engine.entrypoints.worker.closure_offer_events import ClosureOfferScheduledHandler
from request_engine.entrypoints.worker.outbox_runtime import (
    RESERVATION_LIFECYCLE_EVENT_TYPES,
    FencedOutboxInternalHandler,
    OutboxEvent,
    OutboxInternalHandler,
    OutboxPipelineProcessor,
    OutboxPublisher,
    ReservationLifecycleOutboxHandler,
)
from request_engine.entrypoints.worker.provider_event_router import (
    ProviderEventHandler,
    ProviderEventKey,
    ProviderEventRouter,
)
from request_engine.entrypoints.worker.queue_turn_events import QueueTurnNoticeHandler
from request_engine.entrypoints.worker.receivable_notice_events import (
    PaymentNoticeScheduledHandler,
)
from request_engine.modules.booking.adapters.db.notice_reader import (
    PostgresFollowUpRecallGuard,
    PostgresNoShowNoticeGuard,
)
from request_engine.modules.booking.adapters.worker.no_show import NoShowScheduledHandler
from request_engine.modules.communications.adapters.db.notification_scheduler import (
    NotificationStepFire,
)
from request_engine.modules.communications.adapters.db.preference_store import (
    PostgresPreferenceCheck,
)
from request_engine.modules.communications.adapters.db.reminder_occurrences import (
    PostgresReminderOccurrenceCommands,
)
from request_engine.modules.communications.adapters.worker.scheduled_delivery import (
    CommunicationDeliveryScheduledHandler,
)
from request_engine.modules.communications.adapters.worker.staff_invitation_delivery import (
    StaffInvitationDeliveryScheduledHandler,
)
from request_engine.modules.communications.contracts.delivery import CommunicationDeliveryProvider
from request_engine.modules.communications.contracts.notification_programs import (
    SubjectDueCheck,
)
from request_engine.modules.queue.adapters.db.turn_no_show_notice import PostgresTurnNoShowGuard
from request_engine.modules.queue.adapters.worker.queue_day import QueueDayRuntime
from request_engine.modules.queue.adapters.worker.slot_offer_expiry import (
    SlotOfferExpiryScheduledHandler,
)
from request_engine.modules.receivables.adapters.db.receivable_plans import (
    PostgresReceivablePlans,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.events.provider_events import PostgresProviderEventWorker
from request_engine.platform.observability.worker_telemetry import create_worker_telemetry
from request_engine.platform.outbox.worker import PostgresOutboxWorker
from request_engine.platform.scheduling.postgres import PostgresScheduledActionWorker
from request_engine.platform.secrets.delivery import RecoverySecretDelivery
from request_engine.platform.worker.runtime import FencedWorkerRuntime, WorkerRuntimeConfig


def _chain_handlers(
    first: OutboxInternalHandler, second: OutboxInternalHandler
) -> OutboxInternalHandler:
    """Run two idempotent handlers of the same Outbox fact, in order."""

    async def chained(event: OutboxEvent) -> None:
        await first(event)
        await second(event)

    return chained


NoShowHandlerFactory = Callable[[SessionFactory], NoShowScheduledHandler]
SlotOfferExpiryHandlerFactory = Callable[[SessionFactory], SlotOfferExpiryScheduledHandler]
ReservationLifecycleHandlerFactory = Callable[[SessionFactory], ReservationLifecycleOutboxHandler]
ClosureOfferHandlerFactory = Callable[[SessionFactory], ClosureOfferScheduledHandler]
QueueTurnNoticeHandlerFactory = Callable[[SessionFactory], QueueTurnNoticeHandler]
PaymentNoticeHandlerFactory = Callable[[SessionFactory], PaymentNoticeScheduledHandler]
ReceivablePlansFactory = Callable[[SessionFactory], PostgresReceivablePlans]


@dataclass(frozen=True, slots=True)
class WorkerProcessConfig:
    scheduled_actions: WorkerRuntimeConfig = field(default_factory=WorkerRuntimeConfig)
    outbox_messages: WorkerRuntimeConfig = field(default_factory=WorkerRuntimeConfig)
    provider_events: WorkerRuntimeConfig = field(default_factory=WorkerRuntimeConfig)


def build_worker_process(
    *,
    worker_session_factory: SessionFactory,
    domain_session_factory: SessionFactory,
    no_show_factory: NoShowHandlerFactory,
    slot_offer_expiry_factory: SlotOfferExpiryHandlerFactory,
    communication_providers: Mapping[str, CommunicationDeliveryProvider],
    outbox_publisher: OutboxPublisher,
    outbox_internal_handlers: Mapping[str, OutboxInternalHandler],
    provider_event_handlers: Mapping[ProviderEventKey, ProviderEventHandler],
    reservation_lifecycle_factory: ReservationLifecycleHandlerFactory | None = None,
    config: WorkerProcessConfig | None = None,
    identity_recovery_delivery: WorkerRuntime | None = None,
    native_recovery_delivery: WorkerRuntime | None = None,
    native_auth_whatsapp_delivery: WorkerRuntime | None = None,
    staff_invitation_secret_delivery: RecoverySecretDelivery | None = None,
    platform_configuration_invalidation: WorkerRuntime | None = None,
    closure_offer_factory: ClosureOfferHandlerFactory | None = None,
    queue_turn_notices_factory: QueueTurnNoticeHandlerFactory | None = None,
    payment_notice_factory: PaymentNoticeHandlerFactory | None = None,
    notification_due_checks: Mapping[str, SubjectDueCheck] | None = None,
    receivable_plans_factory: ReceivablePlansFactory | None = None,
) -> WorkerProcess:
    """Assemble production workers without crossing runtime credential boundaries."""

    if worker_session_factory is domain_session_factory:
        raise ValueError(
            "worker_session_factory and domain_session_factory must be distinct factories"
        )

    reserved = RESERVATION_LIFECYCLE_EVENT_TYPES & outbox_internal_handlers.keys()
    if reserved:
        names = ", ".join(sorted(reserved))
        raise ValueError(
            "Reservation lifecycle handlers must be assembled through "
            f"reservation_lifecycle_factory/domain_session_factory: {names}"
        )

    runtime_config = config or WorkerProcessConfig()
    scheduled_store = PostgresScheduledActionWorker(worker_session_factory)
    outbox_store = PostgresOutboxWorker(worker_session_factory)
    provider_event_store = PostgresProviderEventWorker(worker_session_factory)

    no_show = no_show_factory(domain_session_factory)
    slot_offer_expiry = slot_offer_expiry_factory(domain_session_factory)
    reminder_occurrences = PostgresReminderOccurrenceCommands(domain_session_factory)
    communication_delivery = CommunicationDeliveryScheduledHandler(
        domain_session_factory,
        scheduled_store,
        communication_providers,
        follow_up_guard=PostgresFollowUpRecallGuard(),
        no_show_guards={
            "appointment_no_show": PostgresNoShowNoticeGuard(),
            "queue_turn_no_show": PostgresTurnNoShowGuard(),
        },
    )
    recovery_assessment = build_recovery_assessment_handler(domain_session_factory)
    scheduled_router = build_scheduled_action_router(
        no_show=no_show,
        slot_offer_expiry=slot_offer_expiry,
        reminder_occurrences=reminder_occurrences,
        communication_delivery=communication_delivery,
        recovery_assessment=recovery_assessment,
        staff_invitation_delivery=StaffInvitationDeliveryScheduledHandler(
            domain_session_factory, scheduled_store, staff_invitation_secret_delivery
        ),
        closure_offers=(
            closure_offer_factory(domain_session_factory)
            if closure_offer_factory is not None
            else None
        ),
        payment_notices=(
            payment_notice_factory(domain_session_factory)
            if payment_notice_factory is not None
            else None
        ),
        notification_steps=NotificationStepFire(
            domain_session_factory,
            notification_due_checks or {},
            preference_check=PostgresPreferenceCheck(),
        ),
        receivable_plans=(
            receivable_plans_factory(domain_session_factory)
            if receivable_plans_factory is not None
            else None
        ),
    )

    internal_handlers = dict(outbox_internal_handlers)
    turn_notices = (
        queue_turn_notices_factory(domain_session_factory)
        if queue_turn_notices_factory is not None
        else None
    )
    if turn_notices is not None:
        for event_type, handler in turn_notices.handlers().items():
            existing = internal_handlers.get(event_type)
            # A closed day (ADR 0030) tells the appointments and releases the turns: both
            # handlers run; each is idempotent, so an Outbox retry repeats nothing.
            internal_handlers[event_type] = (
                _chain_handlers(existing, handler) if existing is not None else handler
            )

    fenced_internal_handlers: dict[str, FencedOutboxInternalHandler] = {}
    if reservation_lifecycle_factory is not None:
        lifecycle = reservation_lifecycle_factory(domain_session_factory)
        fenced_internal_handlers.update(lifecycle.handlers())

    return WorkerProcess(
        scheduled_actions=FencedWorkerRuntime(
            scheduled_store,
            scheduled_router,
            config=runtime_config.scheduled_actions,
            telemetry=create_worker_telemetry("scheduled_action"),
        ),
        outbox_messages=FencedWorkerRuntime(
            outbox_store,
            OutboxPipelineProcessor(
                publisher=outbox_publisher,
                internal_handlers=internal_handlers,
                fenced_internal_handlers=fenced_internal_handlers,
            ),
            config=runtime_config.outbox_messages,
            telemetry=create_worker_telemetry("outbox"),
        ),
        provider_events=FencedWorkerRuntime(
            provider_event_store,
            ProviderEventRouter(provider_event_handlers),
            rejecter=provider_event_store.reject,
            config=runtime_config.provider_events,
            telemetry=create_worker_telemetry("provider_event"),
        ),
        recovery_sweep=build_recovery_sweep(
            worker_session_factory,
            domain_session_factory,
        ),
        identity_recovery_delivery=identity_recovery_delivery,
        native_recovery_delivery=native_recovery_delivery,
        native_auth_whatsapp_delivery=native_auth_whatsapp_delivery,
        platform_configuration_invalidation=platform_configuration_invalidation,
        # B4 and time-based turn notices: close past service days, evaluate notices.
        queue_day=QueueDayRuntime(
            worker_session_factory,
            domain_session_factory,
            on_scope=(turn_notices.notify_queue if turn_notices is not None else None),
        ),
    )
