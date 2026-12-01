from request_engine.entrypoints.worker.closure_offer_events import (
    CLOSURE_OFFER_ACTIONS,
    ClosureOfferScheduledHandler,
)
from request_engine.entrypoints.worker.receivable_notice_events import (
    PaymentNoticeScheduledHandler,
)
from request_engine.entrypoints.worker.scheduled_router import ScheduledActionRouter
from request_engine.modules.booking.adapters.db.lifecycle_scheduling import (
    NO_SHOW_ACTION_TYPE,
    NO_SHOW_ACTION_VERSION,
)
from request_engine.modules.booking.adapters.worker.no_show import NoShowScheduledHandler
from request_engine.modules.booking.contracts.closure_offers import CLOSURE_OFFER_ACTION_VERSION
from request_engine.modules.communications.adapters.db.delivery_store import (
    DISPATCH_ACTION_TYPE,
    DISPATCH_ACTION_VERSION,
    RECONCILE_ACTION_TYPE,
    RECONCILE_ACTION_VERSION,
)
from request_engine.modules.communications.adapters.db.notification_scheduler import (
    NotificationStepFire,
)
from request_engine.modules.communications.adapters.db.reminder_commands import (
    REMINDER_ACTION_TYPE,
    REMINDER_ACTION_VERSION,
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
from request_engine.modules.communications.contracts.notification_programs import (
    NOTIFICATION_STEP_ACTION,
    NOTIFICATION_STEP_ACTION_VERSION,
)
from request_engine.modules.operational_recovery.adapters.worker.scheduled_assessment import (
    REASSESS_ACTION_TYPE,
    REASSESS_ACTION_VERSION,
    RecoveryAssessmentScheduledHandler,
)
from request_engine.modules.queue.adapters.db.slot_offer_quiet_hours import (
    OFFER_AFTER_QUIET_HOURS_ACTION_TYPE,
    OFFER_AFTER_QUIET_HOURS_ACTION_VERSION,
)
from request_engine.modules.queue.adapters.worker.slot_offer_expiry import (
    SLOT_OFFER_EXPIRY_ACTION_TYPE,
    SLOT_OFFER_EXPIRY_ACTION_VERSION,
    SlotOfferExpiryScheduledHandler,
)
from request_engine.modules.receivables.adapters.db.receivable_plans import (
    PLAN_GENERATE_ACTION,
    PLAN_GENERATE_ACTION_VERSION,
    PostgresReceivablePlans,
)
from request_engine.modules.receivables.contracts.notices import (
    PAYMENT_NOTICE_ACTION_VERSION,
    PAYMENT_NOTICE_SEND_ACTION,
)


def build_scheduled_action_router(
    *,
    no_show: NoShowScheduledHandler,
    slot_offer_expiry: SlotOfferExpiryScheduledHandler,
    reminder_occurrences: PostgresReminderOccurrenceCommands,
    communication_delivery: CommunicationDeliveryScheduledHandler,
    recovery_assessment: RecoveryAssessmentScheduledHandler,
    staff_invitation_delivery: StaffInvitationDeliveryScheduledHandler | None = None,
    closure_offers: ClosureOfferScheduledHandler | None = None,
    payment_notices: PaymentNoticeScheduledHandler | None = None,
    notification_steps: NotificationStepFire | None = None,
    receivable_plans: PostgresReceivablePlans | None = None,
) -> ScheduledActionRouter:
    handlers = {
        ("booking", NO_SHOW_ACTION_TYPE, NO_SHOW_ACTION_VERSION): no_show.handle,
        (
            "queue",
            SLOT_OFFER_EXPIRY_ACTION_TYPE,
            SLOT_OFFER_EXPIRY_ACTION_VERSION,
        ): slot_offer_expiry.handle,
        (
            "queue",
            OFFER_AFTER_QUIET_HOURS_ACTION_TYPE,
            OFFER_AFTER_QUIET_HOURS_ACTION_VERSION,
        ): slot_offer_expiry.handle_offer_after_quiet_hours,
        ("communications", REMINDER_ACTION_TYPE, REMINDER_ACTION_VERSION): (
            reminder_occurrences.materialize
        ),
        ("communications", DISPATCH_ACTION_TYPE, DISPATCH_ACTION_VERSION): (
            communication_delivery.handle
        ),
        ("communications", RECONCILE_ACTION_TYPE, RECONCILE_ACTION_VERSION): (
            communication_delivery.handle
        ),
        ("operational_recovery", REASSESS_ACTION_TYPE, REASSESS_ACTION_VERSION): (
            recovery_assessment.handle
        ),
    }
    if staff_invitation_delivery is not None:
        handlers[("communications", "dispatch_staff_invitation", 1)] = (
            staff_invitation_delivery.handle
        )
    if closure_offers is not None:
        for action in CLOSURE_OFFER_ACTIONS:
            handlers[("booking", action, CLOSURE_OFFER_ACTION_VERSION)] = closure_offers.handle
    if payment_notices is not None:
        handlers[("receivables", PAYMENT_NOTICE_SEND_ACTION, PAYMENT_NOTICE_ACTION_VERSION)] = (
            payment_notices.handle
        )
    if notification_steps is not None:
        handlers[("communications", NOTIFICATION_STEP_ACTION, NOTIFICATION_STEP_ACTION_VERSION)] = (
            notification_steps.handle
        )
    if receivable_plans is not None:
        handlers[("receivables", PLAN_GENERATE_ACTION, PLAN_GENERATE_ACTION_VERSION)] = (
            receivable_plans.handle
        )
    return ScheduledActionRouter(handlers)
