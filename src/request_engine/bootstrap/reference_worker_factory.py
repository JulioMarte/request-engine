"""Reference ``REQUEST_ENGINE_WORKER_FACTORY`` composition with lifecycle outbox handling."""

import importlib
import os
from uuid import UUID

from request_engine.bootstrap.communication_providers import (
    build_communication_delivery_providers,
    build_communication_provider_event_handlers,
)
from request_engine.bootstrap.native_auth_whatsapp_delivery_worker import (
    build_native_auth_whatsapp_delivery_worker,
)
from request_engine.bootstrap.native_recovery_delivery_worker import (
    build_native_recovery_delivery_worker,
)
from request_engine.bootstrap.outbound_fence import OutboundSideEffectFence
from request_engine.bootstrap.platform_secrets import build_platform_secret_store
from request_engine.bootstrap.recovery_delivery import (
    RecoveryDeliverySettings,
    build_native_recovery_messenger,
    build_recovery_secret_delivery,
    has_recovery_secret_store_configuration,
)
from request_engine.bootstrap.recovery_delivery_worker import build_recovery_delivery_worker
from request_engine.bootstrap.staff_invitation_delivery import build_staff_invitation_delivery
from request_engine.bootstrap.worker import build_worker_process
from request_engine.entrypoints.worker.app import WorkerProcess
from request_engine.entrypoints.worker.closure_offer_events import (
    ClosureOfferComposition,
    ClosureOfferDeliveryHandler,
    ClosureOfferScheduledHandler,
)
from request_engine.entrypoints.worker.outbox_runtime import (
    OutboxPublisher,
    ReservationLifecycleOutboxHandler,
)
from request_engine.entrypoints.worker.patient_notice_events import PatientNoticeOutboxHandler
from request_engine.entrypoints.worker.queue_turn_events import QueueTurnNoticeHandler
from request_engine.entrypoints.worker.receivable_notice_events import (
    PaymentNoticeComposition,
    PaymentNoticeScheduledHandler,
    PaymentNoticeWithdrawHandler,
)
from request_engine.entrypoints.worker.reservation_lifecycle import PatientNoticeComposition
from request_engine.entrypoints.worker.slot_offer_notice_events import (
    SlotOfferNoticeDroppedHandler,
)
from request_engine.modules.booking.adapters.db.appointment_availability_reader import (
    PostgresAppointmentAvailabilityReader,
)
from request_engine.modules.booking.adapters.db.attendance_commands import (
    PostgresAttendanceCommands,
)
from request_engine.modules.booking.adapters.db.capacity_error_boundary import (
    CapacitySafeSlotOfferCapacity,
)
from request_engine.modules.booking.adapters.db.closure_offer_work import (
    PostgresClosureOfferWork,
)
from request_engine.modules.booking.adapters.db.lifecycle_reader import (
    PostgresReservationLifecycleReader,
)
from request_engine.modules.booking.adapters.db.lifecycle_scheduling import (
    PostgresReservationLifecycleScheduling,
)
from request_engine.modules.booking.adapters.db.notice_reader import (
    PostgresAppointmentStepGuard,
    PostgresFollowUpRecallGuard,
    PostgresReservationNoticeReader,
)
from request_engine.modules.booking.adapters.worker.no_show import NoShowScheduledHandler
from request_engine.modules.communications.adapters.db.appointment_due_checks import (
    FOLLOW_UP_SOURCE_KIND,
    RESERVATION_SOURCE_KIND,
    FollowUpStepDueCheck,
    ReservationStepDueCheck,
)
from request_engine.modules.communications.adapters.db.closure_offer_intent import (
    PostgresClosureOfferNoticeIntent,
    PostgresQuietHoursNight,
    PostgresWhatsAppWarningProbe,
)
from request_engine.modules.communications.adapters.db.notification_scheduler import (
    PostgresNotificationScheduler,
)
from request_engine.modules.communications.adapters.db.patient_notice_intent import (
    PostgresPatientNoticeIntent,
)
from request_engine.modules.communications.adapters.db.payment_notice_intent import (
    PostgresPaymentNoticeIntent,
)
from request_engine.modules.communications.adapters.db.preference_store import (
    PostgresCommunicationPreferences,
)
from request_engine.modules.communications.adapters.db.queue_turn_notice_intent import (
    PostgresQueueTurnNoticeIntent,
)
from request_engine.modules.communications.adapters.db.reservation_lifecycle_intent import (
    PostgresReservationLifecycleNotificationIntent,
)
from request_engine.modules.communications.adapters.db.slot_offer_intent import (
    PostgresSlotOfferNotificationIntent,
)
from request_engine.modules.platform_configuration.adapters.db.invalidation import (
    PlatformConfigurationInvalidationRuntime,
)
from request_engine.modules.platform_configuration.adapters.db.runtime import (
    PostgresActivePlatformConfigurationSource,
)
from request_engine.modules.platform_configuration.adapters.managed_smtp_delivery import (
    ManagedSmtpRecoveryDeliveryChannel,
)
from request_engine.modules.platform_configuration.application.runtime import (
    ActivePlatformConfigurationResolver,
)
from request_engine.modules.queue.adapters.db.released_slot_recovery import (
    PostgresReleasedSlotRecovery,
)
from request_engine.modules.queue.adapters.db.slot_offer_commands import (
    PostgresSlotOfferCommands,
)
from request_engine.modules.queue.adapters.db.turn_closure_release import (
    PostgresTurnClosureRelease,
)
from request_engine.modules.queue.adapters.db.turn_no_show_notice import (
    PostgresTurnNoShowNotice,
)
from request_engine.modules.queue.adapters.db.turn_notice_reader import PostgresTurnNoticeReader
from request_engine.modules.queue.adapters.worker.slot_offer_expiry import (
    SlotOfferExpiryScheduledHandler,
)
from request_engine.modules.receivables.adapters.db.receivable_due_check import (
    PostgresReceivableDueCheck,
)
from request_engine.modules.receivables.adapters.db.receivable_notice_work import (
    PostgresReceivableNoticeWork,
)
from request_engine.modules.receivables.adapters.db.receivable_plans import (
    PostgresReceivablePlans,
)
from request_engine.modules.receivables.contracts.notices import RECEIVABLE_SOURCE_KIND
from request_engine.platform.db.session import (
    SessionFactory,
    create_postgres_engine,
    create_session_factory,
)
from request_engine.platform.observability.p7_metrics import P7OperationalMetrics
from request_engine.platform.security.native_sign_in_code import SignInCodeKey

WEBHOOK_BASE_URL_ENV = "REQUEST_ENGINE_WEBHOOK_BASE_URL"
WEBHOOK_AUTH_HEADER_ENV = "REQUEST_ENGINE_WEBHOOK_AUTH_HEADER"
# Development only: "true" admits http://localhost|127.0.0.1|[::1] as the bootstrap
# webhook URL. Unset/anything else keeps https mandatory. Never set it in production.
WEBHOOK_ALLOW_INSECURE_LOOPBACK_ENV = "REQUEST_ENGINE_WEBHOOK_ALLOW_INSECURE_LOOPBACK"
WORKER_DATABASE_URL_ENV = "REQUEST_ENGINE_WORKER_DATABASE_URL"
APP_DATABASE_URL_ENV = "REQUEST_ENGINE_APP_DATABASE_URL"
WORKER_PRINCIPAL_ID_ENV = "REQUEST_ENGINE_WORKER_PRINCIPAL_ID"
OUTBOX_PUBLISHER_FACTORY_ENV = "REQUEST_ENGINE_OUTBOX_PUBLISHER_FACTORY"
# ADR 0027: same secret as the API/control plane (>= 32 bytes). Unset = WhatsApp
# sign-in codes are never minted or delivered by this worker.
SIGN_IN_CODE_KEY_ENV = "REQUEST_ENGINE_NATIVE_SIGN_IN_CODE_KEY"


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} is required and must not be empty")
    return value


def _webhook_auth_header() -> tuple[str, str] | None:
    raw = os.environ.get(WEBHOOK_AUTH_HEADER_ENV)
    if raw is None:
        return None
    name, separator, value = raw.partition(":")
    if not separator or not name.strip() or not value.strip():
        raise RuntimeError(f"{WEBHOOK_AUTH_HEADER_ENV} must use the form 'Header-Name: value'")
    return name.strip(), value.strip()


def _webhook_allow_insecure_loopback() -> bool:
    raw = os.environ.get(WEBHOOK_ALLOW_INSECURE_LOOPBACK_ENV)
    if raw is None or raw == "" or raw == "false":
        return False
    if raw != "true":
        raise RuntimeError(f"{WEBHOOK_ALLOW_INSECURE_LOOPBACK_ENV} must be 'true' or 'false'")
    return True


def _sign_in_code_key() -> SignInCodeKey | None:
    raw = os.environ.get(SIGN_IN_CODE_KEY_ENV)
    if not raw:
        return None
    try:
        return SignInCodeKey(raw.encode())
    except ValueError as exc:
        raise RuntimeError(f"{SIGN_IN_CODE_KEY_ENV} must contain at least 32 bytes") from exc


def _outbox_publisher() -> OutboxPublisher:
    factory_path = _required_env(OUTBOX_PUBLISHER_FACTORY_ENV)
    module_name, separator, attribute_name = factory_path.partition(":")
    if not separator or not module_name or not attribute_name:
        raise RuntimeError(f"{OUTBOX_PUBLISHER_FACTORY_ENV} must use the form module:factory")
    factory = getattr(importlib.import_module(module_name), attribute_name, None)
    if not callable(factory):
        raise RuntimeError(f"{OUTBOX_PUBLISHER_FACTORY_ENV} {factory_path!r} is not callable")
    publisher = factory()
    if not isinstance(publisher, OutboxPublisher):
        raise RuntimeError(f"{OUTBOX_PUBLISHER_FACTORY_ENV} factory result is not OutboxPublisher")
    return publisher


def _patient_notices(session_factory: SessionFactory) -> PatientNoticeComposition:
    return PatientNoticeComposition(
        reader=PostgresReservationNoticeReader(session_factory),
        notices=PostgresPatientNoticeIntent(
            session_factory, follow_up_guard=PostgresFollowUpRecallGuard()
        ),
    )


def _closure_offer_work(
    session_factory: SessionFactory, worker_principal_id: UUID
) -> PostgresClosureOfferWork:
    return PostgresClosureOfferWork(
        session_factory,
        availability=PostgresAppointmentAvailabilityReader(session_factory),
        worker_principal_id=worker_principal_id,
        warnings=PostgresWhatsAppWarningProbe(session_factory),
        night=PostgresQuietHoursNight(session_factory),
    )


def create_worker() -> WorkerProcess:
    """Assemble the production worker; misconfiguration fails before any I/O."""

    worker_database_url = _required_env(WORKER_DATABASE_URL_ENV)
    worker_sessions = create_session_factory(create_postgres_engine(worker_database_url))
    domain_sessions = create_session_factory(
        create_postgres_engine(_required_env(APP_DATABASE_URL_ENV))
    )
    worker_principal_id = UUID(_required_env(WORKER_PRINCIPAL_ID_ENV))
    outbound_fence = OutboundSideEffectFence.from_environment()
    operational_metrics = P7OperationalMetrics()

    platform_configuration_resolver = ActivePlatformConfigurationResolver(
        source=PostgresActivePlatformConfigurationSource(worker_sessions),
        secret_store=build_platform_secret_store(),
        telemetry=operational_metrics,
    )
    platform_configuration_invalidation = PlatformConfigurationInvalidationRuntime(
        database_url=worker_database_url,
        invalidate=platform_configuration_resolver.invalidate,
    )
    webhook_base_url = os.environ.get(WEBHOOK_BASE_URL_ENV) or None
    webhook_auth_header = _webhook_auth_header()
    if webhook_auth_header is not None and webhook_base_url is None:
        raise RuntimeError(
            f"{WEBHOOK_BASE_URL_ENV} is required when {WEBHOOK_AUTH_HEADER_ENV} is set"
        )
    providers = outbound_fence.communications(
        build_communication_delivery_providers(
            webhook_base_url=webhook_base_url,
            webhook_auth_header=webhook_auth_header,
            managed_webhook_resolver=platform_configuration_resolver,
            webhook_allow_insecure_loopback=_webhook_allow_insecure_loopback(),
        )
    )

    recovery_settings = RecoveryDeliverySettings()
    if has_recovery_secret_store_configuration(recovery_settings):
        bootstrap_smtp = build_native_recovery_messenger(recovery_settings)
        managed_smtp = ManagedSmtpRecoveryDeliveryChannel(
            resolver=platform_configuration_resolver,
            fallback=bootstrap_smtp,
            reset_url=recovery_settings.recovery_reset_url,
            operational_metrics=operational_metrics,
        )
        delivery = build_recovery_secret_delivery(
            recovery_settings,
            channel_override=managed_smtp,
        )
    else:
        delivery = build_recovery_secret_delivery(recovery_settings)
    delivery = outbound_fence.secret_delivery(delivery)
    invitation_delivery = outbound_fence.secret_delivery(
        build_staff_invitation_delivery(recovery_settings, resolver=platform_configuration_resolver)
    )
    identity_recovery_delivery = (
        build_recovery_delivery_worker(worker_sessions, delivery) if delivery is not None else None
    )
    native_recovery_delivery = (
        build_native_recovery_delivery_worker(worker_sessions, delivery)
        if delivery is not None
        else None
    )
    sign_in_code_key = _sign_in_code_key()
    native_auth_whatsapp_delivery = (
        build_native_auth_whatsapp_delivery_worker(worker_sessions, providers, sign_in_code_key)
        if sign_in_code_key is not None
        else None
    )
    return build_worker_process(
        worker_session_factory=worker_sessions,
        domain_session_factory=domain_sessions,
        no_show_factory=lambda factory: NoShowScheduledHandler(
            PostgresAttendanceCommands(factory),
            worker_principal_id=worker_principal_id,
        ),
        slot_offer_expiry_factory=lambda factory: SlotOfferExpiryScheduledHandler(
            PostgresSlotOfferCommands(
                factory,
                capacity=CapacitySafeSlotOfferCapacity(),
                notification=PostgresSlotOfferNotificationIntent(),
            )
        ),
        communication_providers=providers,
        outbox_publisher=outbound_fence.outbox(_outbox_publisher()),
        outbox_internal_handlers={
            **PatientNoticeOutboxHandler(
                _patient_notices(domain_sessions),
                closure_offers=_closure_offer_work(domain_sessions, worker_principal_id),
            ).handlers(),
            **ClosureOfferDeliveryHandler(
                _closure_offer_work(domain_sessions, worker_principal_id)
            ).handlers(),
            **PaymentNoticeWithdrawHandler(PostgresPaymentNoticeIntent(domain_sessions)).handlers(),
            # Audit 2026-12-01: an offer whose notice was dropped in quiet hours is withdrawn.
            **SlotOfferNoticeDroppedHandler(
                PostgresSlotOfferCommands(
                    domain_sessions,
                    capacity=CapacitySafeSlotOfferCapacity(),
                    notification=PostgresSlotOfferNotificationIntent(),
                ),
                worker_principal_id=worker_principal_id,
            ).handlers(),
        },
        notification_due_checks={
            RECEIVABLE_SOURCE_KIND: PostgresReceivableDueCheck(PostgresCommunicationPreferences()),
            RESERVATION_SOURCE_KIND: ReservationStepDueCheck(PostgresAppointmentStepGuard()),
            FOLLOW_UP_SOURCE_KIND: FollowUpStepDueCheck(PostgresFollowUpRecallGuard()),
        },
        receivable_plans_factory=lambda factory: PostgresReceivablePlans(
            factory, PostgresNotificationScheduler(), PostgresCommunicationPreferences()
        ),
        payment_notice_factory=lambda factory: PaymentNoticeScheduledHandler(
            PaymentNoticeComposition(
                work=PostgresReceivableNoticeWork(factory, PostgresCommunicationPreferences()),
                notices=PostgresPaymentNoticeIntent(factory),
            )
        ),
        closure_offer_factory=lambda factory: ClosureOfferScheduledHandler(
            ClosureOfferComposition(
                work=_closure_offer_work(factory, worker_principal_id),
                reader=PostgresReservationNoticeReader(factory),
                notices=PostgresClosureOfferNoticeIntent(factory),
            )
        ),
        queue_turn_notices_factory=lambda factory: QueueTurnNoticeHandler(
            PostgresTurnNoticeReader(factory),
            PostgresQueueTurnNoticeIntent(factory),
            closures=PostgresTurnClosureRelease(factory),
            no_shows=PostgresTurnNoShowNotice(factory),
        ),
        provider_event_handlers=build_communication_provider_event_handlers(domain_sessions),
        reservation_lifecycle_factory=lambda factory: ReservationLifecycleOutboxHandler(
            worker_principal_id=worker_principal_id,
            reader=PostgresReservationLifecycleReader(factory),
            scheduling=PostgresReservationLifecycleScheduling(factory),
            notifications=PostgresReservationLifecycleNotificationIntent(factory),
            recovery=PostgresReleasedSlotRecovery(
                factory,
                capacity=CapacitySafeSlotOfferCapacity(),
                notification=PostgresSlotOfferNotificationIntent(),
            ),
            patient_notices=_patient_notices(factory),
        ),
        identity_recovery_delivery=identity_recovery_delivery,
        native_recovery_delivery=native_recovery_delivery,
        native_auth_whatsapp_delivery=native_auth_whatsapp_delivery,
        staff_invitation_secret_delivery=invitation_delivery,
        platform_configuration_invalidation=platform_configuration_invalidation,
    )
