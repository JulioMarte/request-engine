from uuid import UUID

from fastapi import FastAPI

import request_engine.modules.booking.api as booking_api
import request_engine.modules.booking.api.live_capacity as booking_live_capacity
import request_engine.modules.booking.api.onboarding as booking_onboarding
import request_engine.modules.booking.api.operational_schedule as booking_operational_schedule
import request_engine.modules.booking.api.recovery_schedule as booking_recovery_schedule
import request_engine.modules.catalog.api.onboarding as catalog_onboarding
import request_engine.modules.catalog.api.recovery_schedule as catalog_recovery_schedule
import request_engine.modules.communications.api.onboarding as communications_onboarding
import request_engine.modules.onboarding.api as onboarding_api
import request_engine.modules.operational_copilot.api as copilot_api
import request_engine.modules.operational_recovery.api as recovery_api
import request_engine.modules.queue.api as queue_api
import request_engine.modules.queue.api.onboarding as queue_onboarding
import request_engine.modules.tenancy.api as tenancy_api
from request_engine.modules.booking.api.authority_inspection import (
    build_resource_authority_inspector,
)
from request_engine.modules.booking.api.copilot import build_copilot_booking_reader
from request_engine.modules.booking.api.recovery import build_recovery_booking_port
from request_engine.modules.catalog.api import install_http as install_catalog_http
from request_engine.modules.catalog.api.copilot import build_copilot_catalog_reader
from request_engine.modules.communications.api import (
    build_communication_preferences,
    build_notification_scheduler,
    build_staff_invitation_delivery_recorder,
    build_third_party_consent_notification,
)
from request_engine.modules.communications.api import (
    install_http as install_communications_http,
)
from request_engine.modules.communications.api.recovery import build_recovery_communication_port
from request_engine.modules.delivery.api import install_http as install_delivery_http
from request_engine.modules.delivery.api.live_capacity import (
    build_live_capacity_source as build_delivery_live_capacity_source,
)
from request_engine.modules.discovery.api.publication_runtime import (
    build_discovery_publication_runtime,
)
from request_engine.modules.live_capacity.api import install_http as install_live_capacity_http
from request_engine.modules.live_capacity.api.recovery import build_recovery_capacity_source
from request_engine.modules.queue.api.copilot import build_copilot_queue_runtime
from request_engine.modules.queue.api.live_capacity import (
    build_live_capacity_source as build_queue_live_capacity_source,
)
from request_engine.modules.receivables.api import install_http as install_receivables_http
from request_engine.modules.requests.api import install_http as install_requests_http
from request_engine.modules.requests.api import install_third_party_consent_http
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.secrets.delivery import RecoverySecretStaging
from request_engine.platform.security.http import ActorResolver
from request_engine.platform.security.native_passkey_enrollment import (
    NativePasskeyEnrollmentService,
)
from request_engine.platform.security.native_recovery_addresses import (
    NativeRecoveryAddressService,
)
from request_engine.platform.security.oidc_link import OidcLinkVerifier
from request_engine.platform.security.subject_http import HttpSubjectResolver


def install_business_modules(
    app: FastAPI,
    *,
    session_factory: SessionFactory,
    actor_resolver: ActorResolver,
    slot_offer_ports: queue_api.QueueSlotOfferHttpPorts | None,
    subject_resolver: HttpSubjectResolver | None = None,
    staff_invitation_delivery: RecoverySecretStaging | None = None,
    staff_invitation_accept_url: str | None = None,
    appointment_option_signing_key: bytes | None = None,
    appointment_option_codec: booking_api.AppointmentOptionCodec | None = None,
    identity_exchange_fingerprint_key: bytes | None = None,
    identity_link_verifier: OidcLinkVerifier | None = None,
    native_identity_authority_id: UUID | None = None,
    passkey_enrollment: NativePasskeyEnrollmentService | None = None,
    native_recovery_addresses: NativeRecoveryAddressService | None = None,
) -> None:
    tenancy_api.install_http(
        app,
        session_factory=session_factory,
        actor_resolver=actor_resolver,
        subject_resolver=subject_resolver,
        invitation_secret_delivery=staff_invitation_delivery,
        invitation_delivery_recorder=build_staff_invitation_delivery_recorder(),
        invitation_acceptance_url=staff_invitation_accept_url,
        identity_exchange_fingerprint_key=identity_exchange_fingerprint_key,
        identity_link_verifier=identity_link_verifier,
        resource_authority_inspectors=(build_resource_authority_inspector(session_factory),),
        native_identity_authority_id=native_identity_authority_id,
        passkey_enrollment=passkey_enrollment,
        native_recovery_addresses=native_recovery_addresses,
    )
    install_requests_http(app, session_factory=session_factory, actor_resolver=actor_resolver)
    install_catalog_http(app, session_factory=session_factory, actor_resolver=actor_resolver)
    consented_changes = booking_api.install_http(
        app,
        session_factory=session_factory,
        actor_resolver=actor_resolver,
        party_authority_reader=tenancy_api.build_party_authority_reader(session_factory),
        appointment_option_signing_key=appointment_option_signing_key,
        appointment_option_codec=appointment_option_codec,
    )
    install_third_party_consent_http(
        app,
        session_factory=session_factory,
        actor_resolver=actor_resolver,
        booking=consented_changes,
        notification=build_third_party_consent_notification(),
    )
    queue_api.install_http(
        app,
        session_factory=session_factory,
        actor_resolver=actor_resolver,
        slot_offer_ports=slot_offer_ports,
    )
    install_delivery_http(app, session_factory=session_factory, actor_resolver=actor_resolver)
    booking_capacity = booking_live_capacity.build_live_capacity_source()
    queue_capacity = build_queue_live_capacity_source()
    delivery_capacity = build_delivery_live_capacity_source()
    install_live_capacity_http(
        app,
        session_factory=session_factory,
        actor_resolver=actor_resolver,
        booking_source=booking_capacity,
        queue_source=queue_capacity,
        delivery_source=delivery_capacity,
    )
    install_communications_http(app, session_factory=session_factory, actor_resolver=actor_resolver)
    install_receivables_http(
        app,
        session_factory=session_factory,
        actor_resolver=actor_resolver,
        reminder_scheduler=build_notification_scheduler(),
        preferences=build_communication_preferences(),
    )
    onboarding_api.install_http(
        app,
        actor_resolver=actor_resolver,
        party_reader=tenancy_api.build_onboarding_business_party_reader(session_factory),
        catalog_reader=catalog_onboarding.build_onboarding_catalog_reader(session_factory),
        booking_reader=booking_onboarding.build_onboarding_booking_reader(session_factory),
        queue_reader=queue_onboarding.build_onboarding_queue_reader(session_factory),
        communications_reader=communications_onboarding.build_onboarding_communications_reader(
            session_factory
        ),
        identity_reader=tenancy_api.build_onboarding_identity_facts_reader(session_factory),
    )
    recovery_capacity = build_recovery_capacity_source(
        session_factory,
        booking_source=booking_capacity,
        queue_source=queue_capacity,
        delivery_source=delivery_capacity,
    )
    queue_runtime = build_copilot_queue_runtime(session_factory)
    discovery_runtime = build_discovery_publication_runtime(session_factory)
    recovery = recovery_api.install_http(
        app,
        session_factory=session_factory,
        actor_resolver=actor_resolver,
        capacity=recovery_capacity,
        booking=build_recovery_booking_port(session_factory),
        communications=build_recovery_communication_port(session_factory),
        intake=recovery_api.adapt_queue_intake(queue_runtime.intake),
        location_schedule=recovery_api.adapt_location_schedule(
            catalog_recovery_schedule.build_recovery_location_schedule_port(session_factory)
        ),
        assignment_schedule=booking_recovery_schedule.build_recovery_assignment_schedule_port(
            session_factory
        ),
    )
    copilot_api.install_http(
        app,
        actor_resolver=actor_resolver,
        at_risk_reader=copilot_api.build_live_capacity_at_risk_reader(recovery_capacity),
        proposal_reader=recovery.service,
        authority_reader=tenancy_api.build_operational_authority_party_reader(session_factory),
        recovery_executor=recovery.service,
        intake_executor=recovery.workflow,
        extend_day_executor=recovery.workflow,
        operational_schedule=booking_operational_schedule.build_operational_assignment_schedule_port(
            session_factory
        ),
        discovery_executor=discovery_runtime,
        discovery_reader=discovery_runtime,
        booking_reader=build_copilot_booking_reader(session_factory),
        catalog_reader=build_copilot_catalog_reader(session_factory),
        queue_reader=queue_runtime.queues,
        queue_intake_reader=queue_runtime.intake,
        recovery_incident_reader=recovery.incidents,
    )
