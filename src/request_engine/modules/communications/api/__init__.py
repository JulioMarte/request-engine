from fastapi import FastAPI

from request_engine.modules.communications.adapters.db.channel_configuration_reader import (
    PostgresChannelConfigurationReader,
)
from request_engine.modules.communications.adapters.db.communication_summary_reader import (
    PostgresCommunicationSummaryReader,
)
from request_engine.modules.communications.adapters.db.delivery_settings_store import (
    PostgresDeliverySettingsStore,
)
from request_engine.modules.communications.adapters.db.notification_scheduler import (
    PostgresNotificationScheduler,
)
from request_engine.modules.communications.adapters.db.organization_channel_policy_commands import (
    PostgresOrganizationChannelPolicyCommands,
)
from request_engine.modules.communications.adapters.db.preference_store import (
    PostgresCommunicationPreferences,
    PostgresPreferenceCommands,
)
from request_engine.modules.communications.adapters.db.quiet_hours_store import (
    PostgresQuietHoursStore,
)
from request_engine.modules.communications.adapters.db.reminder_commands import (
    PostgresReminderCommands,
)
from request_engine.modules.communications.adapters.db.reminder_reader import (
    PostgresReminderPlanReader,
)
from request_engine.modules.communications.adapters.db.staff_invitation_delivery import (
    PostgresStaffInvitationDeliveryRecorder,
)
from request_engine.modules.communications.adapters.db.third_party_consent_intent import (
    PostgresThirdPartyConsentNotificationIntent,
)
from request_engine.modules.communications.api.channel_policy_router import (
    create_channel_policy_router,
)
from request_engine.modules.communications.api.delivery_settings_router import (
    create_delivery_settings_router,
)
from request_engine.modules.communications.api.errors import communications_error_handler
from request_engine.modules.communications.api.preferences_router import create_preferences_router
from request_engine.modules.communications.api.quiet_hours_router import (
    create_quiet_hours_router,
)
from request_engine.modules.communications.api.router import create_router
from request_engine.modules.communications.api.summary_router import create_summary_router
from request_engine.modules.communications.contracts.communication_preferences import (
    CommunicationPreferences,
)
from request_engine.modules.communications.contracts.notification_programs import (
    NotificationScheduler,
)
from request_engine.modules.communications.contracts.staff_invitations import (
    StaffInvitationDeliveryRecorder,
)
from request_engine.modules.communications.domain.errors import CommunicationsError
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.http import ActorResolver


def build_third_party_consent_notification() -> PostgresThirdPartyConsentNotificationIntent:
    """Holder consent message intent for the Requests third-party consent envelope."""

    return PostgresThirdPartyConsentNotificationIntent()


def build_notification_scheduler() -> NotificationScheduler:
    """The one notification scheduler (N1) other modules call in their own transaction."""

    return PostgresNotificationScheduler()


def build_communication_preferences() -> CommunicationPreferences:
    """Recipient preferences (N2) other modules record or read in their own transaction."""

    return PostgresCommunicationPreferences()


def build_staff_invitation_delivery_recorder() -> StaffInvitationDeliveryRecorder:
    """Publish the owner-selected transactional invitation delivery connection."""
    return PostgresStaffInvitationDeliveryRecorder()


def install_http(
    app: FastAPI,
    *,
    session_factory: SessionFactory,
    actor_resolver: ActorResolver,
) -> None:
    """Connect the public ReminderPlan surface to the HTTP process."""

    commands = PostgresReminderCommands(session_factory)
    app.add_exception_handler(CommunicationsError, communications_error_handler)
    app.include_router(
        create_router(
            commands=commands,
            reader=PostgresReminderPlanReader(session_factory),
            actor_resolver=actor_resolver,
        )
    )
    app.include_router(
        create_summary_router(
            reader=PostgresCommunicationSummaryReader(session_factory),
            actor_resolver=actor_resolver,
        )
    )
    quiet_hours = PostgresQuietHoursStore(session_factory)
    app.include_router(
        create_quiet_hours_router(
            handler=quiet_hours, reader=quiet_hours, actor_resolver=actor_resolver
        )
    )
    app.include_router(
        create_preferences_router(
            handler=PostgresPreferenceCommands(session_factory), actor_resolver=actor_resolver
        )
    )
    app.include_router(
        create_delivery_settings_router(
            handler=PostgresDeliverySettingsStore(session_factory),
            actor_resolver=actor_resolver,
        )
    )
    app.include_router(
        create_channel_policy_router(
            handler=PostgresOrganizationChannelPolicyCommands(session_factory),
            actor_resolver=actor_resolver,
            reader=PostgresChannelConfigurationReader(session_factory),
        )
    )
