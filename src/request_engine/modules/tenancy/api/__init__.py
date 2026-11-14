from collections.abc import Sequence
from uuid import UUID

from fastapi import APIRouter, FastAPI, Request

from request_engine.modules.tenancy.adapters.db.agent_governance_commands import (
    PostgresAgentGovernanceCommands,
)
from request_engine.modules.tenancy.adapters.db.agent_governance_reader import (
    PostgresAgentGovernanceReader,
)
from request_engine.modules.tenancy.adapters.db.agent_policy_commands import (
    PostgresAgentPolicyCommands,
)
from request_engine.modules.tenancy.adapters.db.agent_representations import (
    PostgresAgentRepresentations,
)
from request_engine.modules.tenancy.adapters.db.bootstrap_operational_authority_commands import (
    PostgresBootstrapOperationalAuthorityCommands,
)
from request_engine.modules.tenancy.adapters.db.controller_policy_adoption_commands import (
    PostgresControllerPolicyAdoptionCommands,
)
from request_engine.modules.tenancy.adapters.db.controller_policy_commands import (
    PostgresControllerPolicyCommands,
)
from request_engine.modules.tenancy.adapters.db.delegation_commands import (
    PostgresDelegationCommands,
)
from request_engine.modules.tenancy.adapters.db.identity_binding_admin_reader import (
    PostgresIdentityBindingAdminReader,
)
from request_engine.modules.tenancy.adapters.db.identity_binding_commands import (
    PostgresIdentityBindingCommands,
)
from request_engine.modules.tenancy.adapters.db.identity_link_commands import (
    PostgresIdentityLinkCommands,
)
from request_engine.modules.tenancy.adapters.db.identity_link_intent_reader import (
    PostgresIdentityLinkIntentReader,
)
from request_engine.modules.tenancy.adapters.db.integration_governance_commands import (
    PostgresIntegrationGovernanceCommands,
)
from request_engine.modules.tenancy.adapters.db.integration_governance_reader import (
    PostgresIntegrationGovernanceReader,
)
from request_engine.modules.tenancy.adapters.db.onboarding_identity_reader import (
    PostgresOnboardingIdentityFactsReader,
)
from request_engine.modules.tenancy.adapters.db.onboarding_party_reader import (
    PostgresBusinessPartyReader,
)
from request_engine.modules.tenancy.adapters.db.operational_profile_commands import (
    PostgresOperationalProfileCommands,
)
from request_engine.modules.tenancy.adapters.db.party_authority_operational_reader import (
    PostgresOperationalAuthorityPartyReader,
)
from request_engine.modules.tenancy.adapters.db.party_authority_reader import (
    PostgresPartyAuthorityReader,
)
from request_engine.modules.tenancy.adapters.db.principal_authority_reader import (
    PostgresPrincipalAuthorityReader,
)
from request_engine.modules.tenancy.adapters.db.principal_contact_commands import (
    PostgresPrincipalContactCommands,
)
from request_engine.modules.tenancy.adapters.db.self_authority_reader import (
    PostgresSelfAuthorityReader,
)
from request_engine.modules.tenancy.adapters.db.self_organization_reader import (
    PostgresSelfOrganizationReader,
)
from request_engine.modules.tenancy.adapters.db.self_service_account_commands import (
    PostgresSelfServiceAccountCommands,
)
from request_engine.modules.tenancy.adapters.db.staff_history_reader import (
    PostgresStaffHistoryReader,
)
from request_engine.modules.tenancy.adapters.db.staff_invitation_commands import (
    PostgresStaffInvitationCommands,
)
from request_engine.modules.tenancy.adapters.db.staff_invitation_proposal_commands import (
    PostgresStaffInvitationProposalCommands,
)
from request_engine.modules.tenancy.adapters.db.staff_invitee_passkey_enrollment import (
    PostgresStaffInviteePasskeyEnrollment,
)
from request_engine.modules.tenancy.adapters.db.staff_membership_commands import (
    PostgresStaffMembershipCommands,
)
from request_engine.modules.tenancy.adapters.db.staff_membership_reader import (
    PostgresStaffMembershipReader,
)
from request_engine.modules.tenancy.adapters.db.staff_representations import (
    PostgresStaffRepresentations,
)
from request_engine.modules.tenancy.api.agent_governance_errors import (
    add_agent_governance_error_handlers,
)
from request_engine.modules.tenancy.api.agent_governance_reads import add_agent_governance_reads
from request_engine.modules.tenancy.api.agent_governance_routes import (
    add_agent_governance_routes,
)
from request_engine.modules.tenancy.api.agent_policy_errors import (
    add_agent_policy_error_handlers,
)
from request_engine.modules.tenancy.api.agent_policy_routes import add_agent_policy_routes
from request_engine.modules.tenancy.api.agent_representation_routes import (
    add_agent_representation_routes,
)
from request_engine.modules.tenancy.api.bootstrap_authority_routes import (
    bootstrap_authority_error_handler,
    create_bootstrap_authority_router,
)
from request_engine.modules.tenancy.api.controller_policy_adoption_routes import (
    add_controller_policy_adoption_error_handlers,
    add_controller_policy_adoption_tenant_routes,
)
from request_engine.modules.tenancy.api.controller_policy_routes import (
    add_controller_policy_error_handlers,
    add_controller_policy_routes,
)
from request_engine.modules.tenancy.api.delegation_errors import add_delegation_error_handlers
from request_engine.modules.tenancy.api.delegation_routes import add_delegation_routes
from request_engine.modules.tenancy.api.identity_binding_routes import (
    add_identity_binding_error_handlers,
    add_identity_binding_routes,
)
from request_engine.modules.tenancy.api.identity_exchange_http import install_identity_exchange_http
from request_engine.modules.tenancy.api.identity_link_routes import (
    add_identity_link_error_handlers,
    add_identity_link_routes,
)
from request_engine.modules.tenancy.api.integration_governance_errors import (
    add_integration_governance_error_handlers,
)
from request_engine.modules.tenancy.api.integration_governance_routes import (
    add_integration_governance_routes,
)
from request_engine.modules.tenancy.api.operational_router import create_operational_router
from request_engine.modules.tenancy.api.party_registry_http import install_party_registry_http
from request_engine.modules.tenancy.api.passkey_enrollment import install_passkey_enrollment_http
from request_engine.modules.tenancy.api.resource_authority_inspection import (
    add_resource_authority_inspection_error_handlers,
    create_resource_authority_inspection_router,
)
from request_engine.modules.tenancy.api.self_authority import (
    create_self_authority_router,
    self_authority_error_handler,
)
from request_engine.modules.tenancy.api.self_organizations import create_self_organization_router
from request_engine.modules.tenancy.api.self_service_accounts import (
    install_self_service_account_http,
)
from request_engine.modules.tenancy.api.staff_contact_errors import add_staff_contact_error_handlers
from request_engine.modules.tenancy.api.staff_contact_routes import add_staff_contact_routes
from request_engine.modules.tenancy.api.staff_history_reads import add_staff_history_reads
from request_engine.modules.tenancy.api.staff_invitation_proposals import (
    create_staff_invitation_proposal_router,
)
from request_engine.modules.tenancy.api.staff_invitations import create_staff_invitation_router
from request_engine.modules.tenancy.api.staff_membership_errors import (
    add_staff_membership_error_handlers,
)
from request_engine.modules.tenancy.api.staff_membership_reads import add_staff_membership_reads
from request_engine.modules.tenancy.api.staff_membership_routes import add_staff_membership_routes
from request_engine.modules.tenancy.api.staff_representation_routes import (
    add_staff_representation_routes,
)
from request_engine.modules.tenancy.application.commands.native_platform_provisioning import (
    NATIVE_INITIAL_CONTROLLER_POLICY as NATIVE_INITIAL_CONTROLLER_POLICY,
)
from request_engine.modules.tenancy.application.commands.staff_invitations import (
    InvitationDeliveryIntent,
)
from request_engine.modules.tenancy.application.commands.staff_membership import (
    StaffMembershipCommands,
)
from request_engine.modules.tenancy.application.errors import BootstrapAuthorityPartyInvalid
from request_engine.modules.tenancy.application.queries.self_authority import (
    AuthorityInspectionDenied,
)
from request_engine.modules.tenancy.contracts.authority import (
    OperationalAuthorityPartyReader,
    PartyAuthorityReader,
)
from request_engine.modules.tenancy.contracts.onboarding_readiness import (
    BusinessPartyReader,
    OnboardingIdentityFactsReader,
)
from request_engine.modules.tenancy.contracts.resource_authority import ResourceAuthorityInspector
from request_engine.platform.db.native_human_auth_store import PostgresNativeHumanAuthStore
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.secrets.delivery import RecoverySecretStaging
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver
from request_engine.platform.security.native_passkey_enrollment import (
    NativePasskeyEnrollmentService,
)
from request_engine.platform.security.native_recovery_addresses import (
    NativeRecoveryAddressService,
)
from request_engine.platform.security.oidc_link import OidcLinkVerifier
from request_engine.platform.security.principal_authority import PrincipalAuthorityReader
from request_engine.platform.security.subject_http import HttpSubjectResolver


def build_party_authority_reader(session_factory: SessionFactory) -> PartyAuthorityReader:
    """Compose the tenant-owned Party authority reader behind the module API surface."""

    return PostgresPartyAuthorityReader(session_factory)


def build_operational_authority_party_reader(
    session_factory: SessionFactory,
) -> OperationalAuthorityPartyReader:
    """Compose the fail-closed operational Party authority reader for composition roots."""

    return PostgresOperationalAuthorityPartyReader(session_factory)


def build_onboarding_business_party_reader(session_factory: SessionFactory) -> BusinessPartyReader:
    """Compose the tenancy-owned business-Party readiness reader for composition roots."""

    return PostgresBusinessPartyReader(session_factory)


def build_onboarding_identity_facts_reader(
    session_factory: SessionFactory,
) -> OnboardingIdentityFactsReader:
    """Compose the tenancy-owned identity/control readiness reader for composition roots."""

    return PostgresOnboardingIdentityFactsReader(session_factory)


def build_principal_authority_reader(session_factory: SessionFactory) -> PrincipalAuthorityReader:
    """Compose the RE-owned Principal authority reader behind the tenancy API surface."""

    return PostgresPrincipalAuthorityReader(session_factory)


def build_staff_membership_commands(session_factory: SessionFactory) -> StaffMembershipCommands:
    """Compose the tenant-owned Staff lifecycle writer behind the module API surface."""

    return PostgresStaffMembershipCommands(session_factory)


def install_http(
    app: FastAPI,
    *,
    session_factory: SessionFactory,
    actor_resolver: ActorResolver,
    subject_resolver: HttpSubjectResolver | None = None,
    invitation_secret_delivery: RecoverySecretStaging | None = None,
    invitation_delivery_recorder: InvitationDeliveryIntent | None = None,
    invitation_acceptance_url: str | None = None,
    identity_exchange_fingerprint_key: bytes | None = None,
    identity_link_verifier: OidcLinkVerifier | None = None,
    resource_authority_inspectors: Sequence[ResourceAuthorityInspector] = (),
    native_identity_authority_id: UUID | None = None,
    passkey_enrollment: NativePasskeyEnrollmentService | None = None,
    native_recovery_addresses: NativeRecoveryAddressService | None = None,
) -> None:
    """Connect tenancy Party, identity-exchange and staff administration HTTP surfaces."""

    if subject_resolver is not None:
        app.include_router(
            create_self_organization_router(
                reader=PostgresSelfOrganizationReader(session_factory),
                subject_resolver=subject_resolver,
            )
        )
        if native_identity_authority_id is not None:
            # ADR 0021: native deployments expose owner self-enrollment and creation.
            self_service = PostgresSelfServiceAccountCommands(
                session_factory, native_authority_id=native_identity_authority_id
            )
            install_self_service_account_http(
                app,
                commands=self_service,
                enrollment=self_service,
                subject_resolver=subject_resolver,
            )
            if passkey_enrollment is not None:
                # ADR 0026: invited owners and staff create their identity with a passkey.
                install_passkey_enrollment_http(
                    app,
                    ceremonies=passkey_enrollment,
                    account_enrollment=self_service,
                    staff_enrollment=PostgresStaffInviteePasskeyEnrollment(
                        session_factory, native_authority_id=native_identity_authority_id
                    ),
                    recovery_addresses=native_recovery_addresses,
                )

    app.add_exception_handler(BootstrapAuthorityPartyInvalid, bootstrap_authority_error_handler)
    app.add_exception_handler(AuthorityInspectionDenied, self_authority_error_handler)
    app.include_router(
        create_self_authority_router(
            reader=PostgresSelfAuthorityReader(session_factory),
            actor_resolver=actor_resolver,
        )
    )
    add_resource_authority_inspection_error_handlers(app)
    app.include_router(
        create_resource_authority_inspection_router(
            inspectors=resource_authority_inspectors,
            actor_resolver=actor_resolver,
        )
    )
    install_party_registry_http(
        app,
        session_factory=session_factory,
        actor_resolver=actor_resolver,
    )
    install_identity_exchange_http(
        app,
        session_factory=session_factory,
        actor_resolver=actor_resolver,
        fingerprint_key=identity_exchange_fingerprint_key,
    )
    app.include_router(
        create_bootstrap_authority_router(
            handler=PostgresBootstrapOperationalAuthorityCommands(session_factory),
            actor_resolver=actor_resolver,
        )
    )
    add_staff_contact_error_handlers(app)
    add_staff_membership_error_handlers(app)

    async def authenticated_actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    invitation_commands = PostgresStaffInvitationCommands(
        session_factory,
        secret_delivery=invitation_secret_delivery,
        delivery_recorder=invitation_delivery_recorder,
        acceptance_url=invitation_acceptance_url,
    )
    app.include_router(
        create_staff_invitation_router(
            commands=invitation_commands,
            authenticated_actor=authenticated_actor,
            subject_resolver=subject_resolver,
        )
    )
    app.include_router(
        create_staff_invitation_proposal_router(
            commands=PostgresStaffInvitationProposalCommands(
                session_factory, invitations=invitation_commands
            ),
            authenticated_actor=authenticated_actor,
        )
    )

    contact_commands = PostgresPrincipalContactCommands(session_factory)
    staff_router = APIRouter(prefix="/v1/staff", tags=["staff"])
    add_staff_membership_reads(
        staff_router,
        reader=PostgresStaffMembershipReader(session_factory),
        authenticated_actor=authenticated_actor,
    )
    add_staff_history_reads(
        staff_router,
        reader=PostgresStaffHistoryReader(session_factory),
        authenticated_actor=authenticated_actor,
    )
    add_staff_contact_routes(
        staff_router,
        register_handler=contact_commands,
        verification_handler=contact_commands,
        confirm_handler=contact_commands,
        authenticated_actor=authenticated_actor,
    )
    add_staff_membership_routes(
        staff_router,
        commands=PostgresStaffMembershipCommands(session_factory),
        authenticated_actor=authenticated_actor,
    )
    add_staff_representation_routes(
        staff_router,
        commands=PostgresStaffRepresentations(session_factory),
        authenticated_actor=authenticated_actor,
    )
    app.include_router(staff_router)

    add_agent_governance_error_handlers(app)
    add_agent_policy_error_handlers(app)
    agents_router = APIRouter(prefix="/v1/agents", tags=["agents"])
    add_agent_governance_reads(
        agents_router,
        reader=PostgresAgentGovernanceReader(session_factory),
        authenticated_actor=authenticated_actor,
    )
    add_agent_governance_routes(
        agents_router,
        commands=PostgresAgentGovernanceCommands(session_factory),
        authenticated_actor=authenticated_actor,
    )
    add_agent_representation_routes(
        agents_router,
        commands=PostgresAgentRepresentations(session_factory),
        authenticated_actor=authenticated_actor,
    )
    add_agent_policy_routes(
        agents_router,
        commands=PostgresAgentPolicyCommands(session_factory),
        authenticated_actor=authenticated_actor,
    )
    app.include_router(agents_router)

    add_integration_governance_error_handlers(app)
    integrations_router = APIRouter(prefix="/v1/integrations", tags=["integrations"])
    add_integration_governance_routes(
        integrations_router,
        commands=PostgresIntegrationGovernanceCommands(session_factory),
        reader=PostgresIntegrationGovernanceReader(session_factory),
        authenticated_actor=authenticated_actor,
    )
    app.include_router(integrations_router)

    add_delegation_error_handlers(app)
    delegations_router = APIRouter(prefix="/v1/delegations", tags=["delegations"])
    add_delegation_routes(
        delegations_router,
        commands=PostgresDelegationCommands(session_factory),
        authenticated_actor=authenticated_actor,
    )
    app.include_router(delegations_router)

    add_identity_binding_error_handlers(app)
    identity_bindings_router = APIRouter(tags=["identity bindings"])
    add_identity_binding_routes(
        identity_bindings_router,
        reader=PostgresIdentityBindingAdminReader(session_factory),
        commands=PostgresIdentityBindingCommands(session_factory),
        authenticated_actor=authenticated_actor,
    )
    app.include_router(identity_bindings_router)

    add_identity_link_error_handlers(app)
    identity_link_router = APIRouter(tags=["identity linking"])
    add_identity_link_routes(
        identity_link_router,
        commands=PostgresIdentityLinkCommands(session_factory),
        proof_reader=PostgresNativeHumanAuthStore(session_factory),
        intent_reader=PostgresIdentityLinkIntentReader(session_factory),
        authenticated_actor=authenticated_actor,
        oidc_verifier=identity_link_verifier,
    )
    app.include_router(identity_link_router)

    add_controller_policy_error_handlers(app)
    controller_policy_router = APIRouter(tags=["controller policy"])
    add_controller_policy_routes(
        controller_policy_router,
        commands=PostgresControllerPolicyCommands(session_factory),
        authenticated_actor=authenticated_actor,
    )
    app.include_router(controller_policy_router)

    add_controller_policy_adoption_error_handlers(app)
    controller_policy_adoption_router = APIRouter(tags=["controller policy adoption"])
    add_controller_policy_adoption_tenant_routes(
        controller_policy_adoption_router,
        commands=PostgresControllerPolicyAdoptionCommands(session_factory),
        authenticated_actor=authenticated_actor,
    )
    app.include_router(controller_policy_adoption_router)


def install_operational_http(
    app: FastAPI,
    *,
    session_factory: SessionFactory,
    actor_resolver: ActorResolver,
) -> None:
    commands = PostgresOperationalProfileCommands(session_factory)
    app.include_router(
        create_operational_router(
            profile_handler=commands,
            contacts_handler=commands,
            actor_resolver=actor_resolver,
        )
    )
