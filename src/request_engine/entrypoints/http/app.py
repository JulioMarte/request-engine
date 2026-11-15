import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID

from fastapi import FastAPI, Request, Response

import request_engine.modules.booking.api as booking_api
from request_engine.entrypoints.http.capabilities import create_capability_router
from request_engine.entrypoints.http.changes_stream import (
    build_change_feed,
    create_change_stream_router,
)
from request_engine.entrypoints.http.error_handlers import add_global_error_handlers
from request_engine.entrypoints.http.mcp_gateway import create_mcp_router
from request_engine.entrypoints.http.module_composition import install_business_modules
from request_engine.entrypoints.http.native_auth import create_native_auth_router
from request_engine.entrypoints.http.native_runtime import (
    OidcAuthRuntime,
    build_native_auth_runtime,
)
from request_engine.entrypoints.http.operation_catalog import create_operation_catalog_router
from request_engine.entrypoints.http.operational_composition import install_operational_modules
from request_engine.entrypoints.http.operator_resolution import (
    DeploymentOperatorActorResolver,
    OperatorCapabilitySource,
)
from request_engine.entrypoints.http.provider_callbacks import create_provider_callback_router
from request_engine.entrypoints.http.security import build_identity_principal_resolver
from request_engine.modules.queue.api import QueueSlotOfferHttpPorts
from request_engine.modules.tenancy.api import build_principal_authority_reader
from request_engine.modules.tenancy.api.staff_action_proofs import (
    create_native_action_proof_router,
)
from request_engine.platform.changes.feed import ChangeFeedSettings
from request_engine.platform.db.agent_budget_enforcer import PostgresAgentBudgetEnforcer
from request_engine.platform.db.agent_policy_reader import PostgresAgentPolicyReader
from request_engine.platform.db.delegation_reader import PostgresDelegationReader
from request_engine.platform.db.native_password_set_store import PostgresNativePasswordSetStore
from request_engine.platform.db.native_recovery_address_store import (
    PostgresNativeRecoveryAddressStore,
)
from request_engine.platform.db.native_sign_in_code_store import PostgresSignInCodeStore
from request_engine.platform.db.passkey_enrollment_store import PostgresPasskeyEnrollmentStore
from request_engine.platform.db.recovery_code_store import PostgresRecoveryCodeStore
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.db.webauthn_store import PostgresWebAuthnStore
from request_engine.platform.events.callbacks import ProviderCallbackAuthenticator
from request_engine.platform.http.authentication_schema import install_authentication_schema
from request_engine.platform.http.request_budget import install_request_budget
from request_engine.platform.secrets.delivery import RecoverySecretStaging
from request_engine.platform.security.acting_operator import (
    ActingOperatorActorResolver,
    OperatorActorResolver,
)
from request_engine.platform.security.agent_policy_http import AgentPolicyActorResolver
from request_engine.platform.security.delegation_http import DelegatedAgentActorResolver
from request_engine.platform.security.discovery import (
    BaselineTenantCapabilityPolicy,
    TenantCapabilityPolicy,
)
from request_engine.platform.security.execution_context import clear_actor_context
from request_engine.platform.security.http import (
    ActorResolver,
    RequestExecutionActorResolver,
    TenantCapabilityActorResolver,
    request_correlation_id,
)
from request_engine.platform.security.native_human_auth import NativeHumanAuthService
from request_engine.platform.security.native_passkey_enrollment import (
    NativePasskeyEnrollmentService,
)
from request_engine.platform.security.native_password_set import NativePasswordSetService
from request_engine.platform.security.native_recovery_addresses import (
    NativeRecoveryAddressService,
    NativeRecoveryMessenger,
)
from request_engine.platform.security.native_session import NativeSessionAuthenticator
from request_engine.platform.security.native_sign_in_code import (
    NativeSignInCodeService,
    SignInCodeKey,
)
from request_engine.platform.security.native_webauthn_action import (
    NativeWebAuthnActionProofService,
)
from request_engine.platform.security.native_webauthn_auth import NativeWebAuthnAuthService
from request_engine.platform.security.native_webauthn_credentials import (
    NativeWebAuthnCredentialService,
)
from request_engine.platform.security.native_webauthn_login import NativeWebAuthnLoginService
from request_engine.platform.security.oidc_http import OidcHttpSubjectResolver
from request_engine.platform.security.oidc_link import OidcLinkVerifier
from request_engine.platform.security.recovery_codes import (
    DEFAULT_RECOVERY_COOLDOWN,
    NativeRecoveryCodeService,
)
from request_engine.platform.security.subject_http import (
    HttpSubjectResolver,
    ProviderNeutralHttpActorResolver,
)
from request_engine.platform.security.webauthn import WebAuthnPolicy

_APPOINTMENT_OPTION_SIGNING_KEY_ENV = "REQUEST_ENGINE_APPOINTMENT_OPTION_SIGNING_KEY"
_IDENTITY_EXCHANGE_KEY_ENV = "REQUEST_ENGINE_IDENTITY_EXCHANGE_KEY"
_CORRELATION_HEADER = "X-Correlation-ID"


async def _request_execution_context(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    correlation_id = request_correlation_id(request)
    try:
        response = await call_next(request)
        response.headers[_CORRELATION_HEADER] = str(correlation_id)
        return response
    finally:
        clear_actor_context()


def create_app(
    *,
    session_factory: SessionFactory,
    actor_resolver: ActorResolver,
    subject_resolver: HttpSubjectResolver | None = None,
    staff_invitation_delivery: RecoverySecretStaging | None = None,
    staff_invitation_accept_url: str | None = None,
    slot_offer_ports: QueueSlotOfferHttpPorts | None = None,
    appointment_option_signing_key: bytes | None = None,
    appointment_option_codec: booking_api.AppointmentOptionCodec | None = None,
    identity_exchange_fingerprint_key: bytes | None = None,
    tenant_capability_policy: TenantCapabilityPolicy | None = None,
    operator_actor_resolver: OperatorActorResolver | None = None,
    operator_capability_source: OperatorCapabilitySource | None = None,
    native_auth_service: NativeHumanAuthService | None = None,
    native_session_authenticator: NativeSessionAuthenticator | None = None,
    native_identity_authority_id: UUID | None = None,
    native_recovery_codes: NativeRecoveryCodeService | None = None,
    native_recovery_addresses: NativeRecoveryAddressService | None = None,
    native_webauthn_login: NativeWebAuthnLoginService | None = None,
    native_webauthn_auth: NativeWebAuthnAuthService | None = None,
    native_webauthn_action: NativeWebAuthnActionProofService | None = None,
    native_webauthn_credentials: NativeWebAuthnCredentialService | None = None,
    native_passkey_enrollment: NativePasskeyEnrollmentService | None = None,
    native_passkey_store: PostgresPasskeyEnrollmentStore | None = None,
    native_recovery_cooldown: timedelta = DEFAULT_RECOVERY_COOLDOWN,
    native_sign_in_codes: NativeSignInCodeService | None = None,
    native_password_set: NativePasswordSetService | None = None,
    identity_link_verifier: OidcLinkVerifier | None = None,
    provider_callback_authenticator: ProviderCallbackAuthenticator | None = None,
    change_feed_settings: ChangeFeedSettings | None = None,
) -> FastAPI:
    """Compose the full single-app HTTP surface (business + operational configuration).

    This is the canonical composition root of Request Engine: business module
    surfaces, the operational configuration surfaces (/v1/operations/*, tenancy
    operational profile/contacts, discovery operational) and the operation
    catalog are all mounted on one app. Authorization is unchanged: capability
    metadata plus granular Representation grant/revoke decide who reaches what.
    The operational installers share the same execution actor resolver chain as
    the business modules, so acting-operator relay, tenant capability filtering
    and correlation binding apply identically.

    Production deployments should prefer create_native_app or
    create_authenticated_app so authentication evidence must pass through
    Request Engine-owned IdentityBinding and Principal-authority resolution.
    This lower-level seam remains temporarily for module/E2E composition while
    legacy tests are migrated away from capability-bearing fake resolvers.
    """

    signing_key = appointment_option_signing_key
    if appointment_option_codec is None and signing_key is None:
        configured_key = os.environ.get(_APPOINTMENT_OPTION_SIGNING_KEY_ENV)
        if configured_key is None:
            raise RuntimeError(
                f"{_APPOINTMENT_OPTION_SIGNING_KEY_ENV} must be configured when no signing key "
                "or codec is supplied explicitly"
            )
        signing_key = configured_key.encode("utf-8")
    identity_key = identity_exchange_fingerprint_key
    if identity_key is None:
        configured_identity_key = os.environ.get(_IDENTITY_EXCHANGE_KEY_ENV)
        if configured_identity_key is not None:
            identity_key = configured_identity_key.encode("utf-8")

    native_components = (
        native_auth_service,
        native_session_authenticator,
        native_identity_authority_id,
    )
    configured_native_components = sum(component is not None for component in native_components)
    if configured_native_components not in (0, len(native_components)):
        raise RuntimeError(
            "Native authentication requires service, session authenticator "
            "and authority id together"
        )

    policy = tenant_capability_policy or BaselineTenantCapabilityPolicy()
    operator_actors = operator_actor_resolver or DeploymentOperatorActorResolver(
        build_principal_authority_reader(session_factory), operator_capability_source
    )
    relay_actor_resolver = ActingOperatorActorResolver(actor_resolver, operator_actors)
    request_actor_resolver = RequestExecutionActorResolver(relay_actor_resolver)
    execution_actor_resolver = TenantCapabilityActorResolver(request_actor_resolver, policy)
    change_feed = build_change_feed(session_factory, change_feed_settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await change_feed.aclose()

    app = FastAPI(
        lifespan=lifespan,
        title="Request Engine",
        version="0.1.0",
        description=(
            "Headless customer-operations API. Supported production composition resolves "
            "authenticated subjects through Request Engine-owned identity and authority state."
        ),
    )
    install_request_budget(app, session_factory=session_factory)
    app.middleware("http")(_request_execution_context)
    add_global_error_handlers(app)
    if (
        native_auth_service is not None
        and native_session_authenticator is not None
        and native_identity_authority_id is not None
    ):
        app.include_router(
            create_native_auth_router(
                service=native_auth_service,
                authenticator=native_session_authenticator,
                identity_authority_id=native_identity_authority_id,
                webauthn_login=native_webauthn_login,
                webauthn_auth=native_webauthn_auth,
                recovery_codes=native_recovery_codes,
                recovery_addresses=native_recovery_addresses,
                webauthn_credentials=native_webauthn_credentials,
                passkey_enrollment=native_passkey_enrollment,
                passkey_store=native_passkey_store,
                recovery_cooldown=native_recovery_cooldown,
                sign_in_codes=native_sign_in_codes,
                password_set=native_password_set,
            )
        )
        if native_webauthn_action is not None:
            # ADR 0023: passkey approval bound to one exact action, resolved through the
            # same tenant actor chain the approved command will use.
            app.include_router(
                create_native_action_proof_router(
                    authenticator=native_session_authenticator,
                    service=native_webauthn_action,
                    tenant_actor=execution_actor_resolver.resolve_actor,
                )
            )
    app.include_router(
        create_capability_router(
            actor_resolver=request_actor_resolver,
            tenant_capability_policy=policy,
        )
    )
    install_business_modules(
        app,
        session_factory=session_factory,
        actor_resolver=execution_actor_resolver,
        subject_resolver=subject_resolver,
        staff_invitation_delivery=staff_invitation_delivery,
        staff_invitation_accept_url=staff_invitation_accept_url,
        slot_offer_ports=slot_offer_ports,
        appointment_option_signing_key=signing_key,
        appointment_option_codec=appointment_option_codec,
        identity_exchange_fingerprint_key=identity_key,
        identity_link_verifier=identity_link_verifier,
        native_identity_authority_id=native_identity_authority_id,
        passkey_enrollment=native_passkey_enrollment,
        native_recovery_addresses=native_recovery_addresses,
    )
    install_operational_modules(
        app,
        session_factory=session_factory,
        actor_resolver=execution_actor_resolver,
    )
    app.include_router(create_operation_catalog_router(actor_resolver=execution_actor_resolver))
    # Invalidation-only change feed (ADR 0020): per-topic owner read capabilities.
    app.state.change_feed = change_feed
    app.include_router(
        create_change_stream_router(feed=change_feed, actor_resolver=execution_actor_resolver)
    )
    if provider_callback_authenticator is not None:
        # Fail closed: without a configured callback authenticator the
        # provider-event surface is not mounted at all.
        app.include_router(
            create_provider_callback_router(
                session_factory=session_factory,
                authenticator=provider_callback_authenticator,
            )
        )
    # MCP transport projection (ADR 0018): grants nothing and re-enters this same app.
    app.include_router(create_mcp_router())
    install_authentication_schema(
        app,
        scheme_name="SubjectBearer",
        description=(
            "Deployment-authenticated bearer evidence, resolved to current Request Engine "
            "identity bindings and authority. Native deployments accept native sessions and "
            "workload credentials, and optional federated OIDC when configured. "
            "Provider-neutral deployments use their configured subject resolver."
        ),
        tenant_context=True,
    )
    return app


def create_authenticated_app(
    *,
    session_factory: SessionFactory,
    subject_resolver: HttpSubjectResolver,
    staff_invitation_delivery: RecoverySecretStaging | None = None,
    staff_invitation_accept_url: str | None = None,
    slot_offer_ports: QueueSlotOfferHttpPorts | None = None,
    appointment_option_signing_key: bytes | None = None,
    appointment_option_codec: booking_api.AppointmentOptionCodec | None = None,
    identity_exchange_fingerprint_key: bytes | None = None,
    tenant_capability_policy: TenantCapabilityPolicy | None = None,
    operator_actor_resolver: OperatorActorResolver | None = None,
    operator_capability_source: OperatorCapabilitySource | None = None,
) -> FastAPI:
    """Compose a provider-neutral deployment from authentication-only evidence."""

    actor_resolver = ProviderNeutralHttpActorResolver(
        subject_resolver=subject_resolver,
        principal_resolver=build_identity_principal_resolver(session_factory),
    )
    return create_app(
        session_factory=session_factory,
        actor_resolver=actor_resolver,
        subject_resolver=subject_resolver,
        staff_invitation_delivery=staff_invitation_delivery,
        staff_invitation_accept_url=staff_invitation_accept_url,
        slot_offer_ports=slot_offer_ports,
        appointment_option_signing_key=appointment_option_signing_key,
        appointment_option_codec=appointment_option_codec,
        identity_exchange_fingerprint_key=identity_exchange_fingerprint_key,
        tenant_capability_policy=tenant_capability_policy,
        operator_actor_resolver=operator_actor_resolver,
        operator_capability_source=operator_capability_source,
    )


def create_native_app(
    *,
    session_factory: SessionFactory,
    native_identity_authority_id: UUID,
    staff_invitation_delivery: RecoverySecretStaging | None = None,
    staff_invitation_accept_url: str | None = None,
    slot_offer_ports: QueueSlotOfferHttpPorts | None = None,
    appointment_option_signing_key: bytes | None = None,
    appointment_option_codec: booking_api.AppointmentOptionCodec | None = None,
    identity_exchange_fingerprint_key: bytes | None = None,
    tenant_capability_policy: TenantCapabilityPolicy | None = None,
    operator_actor_resolver: OperatorActorResolver | None = None,
    operator_capability_source: OperatorCapabilitySource | None = None,
    oidc_subject_resolver: OidcHttpSubjectResolver | None = None,
    identity_link_verifier: OidcLinkVerifier | None = None,
    webauthn_policy: WebAuthnPolicy | None = None,
    webauthn_decoy_key: bytes | None = None,
    native_recovery_messenger: NativeRecoveryMessenger | None = None,
    provider_callback_authenticator: ProviderCallbackAuthenticator | None = None,
    native_recovery_cooldown: timedelta = DEFAULT_RECOVERY_COOLDOWN,
    native_sign_in_code_key: bytes | None = None,
) -> FastAPI:
    """Compose a providerless deployment whose protected routes trust Native evidence.

    This is the zero-external-IdP composition root. Native human sessions and
    first-party workload credentials prove credential possession only; the
    resulting HTTP actor resolver still performs a fresh IdentityBinding and
    Principal-authority lookup on every protected request.

    When ``oidc_subject_resolver`` is provided, JWT-shaped bearers are
    additionally dispatched to the optional federated OIDC arm. Without it the
    deployment behaves exactly as before: a JWT-shaped bearer fails closed as
    unauthenticated and no OIDC configuration is required.
    """

    runtime = build_native_auth_runtime(
        session_factory,
        oidc_runtime=(
            None
            if oidc_subject_resolver is None
            else OidcAuthRuntime(subject_resolver=oidc_subject_resolver)
        ),
    )
    if (webauthn_policy is None) != (webauthn_decoy_key is None):
        raise ValueError("WebAuthn policy and deployment decoy key must be configured together")
    webauthn_store = None if webauthn_policy is None else PostgresWebAuthnStore(session_factory)
    webauthn_auth = (
        None
        if webauthn_store is None or webauthn_policy is None
        else NativeWebAuthnAuthService(
            policy=webauthn_policy,
            store=webauthn_store,
            code_session_passkey_cooldown=native_recovery_cooldown,
        )
    )
    if webauthn_auth is None or webauthn_store is None:
        webauthn_login = None
    else:
        assert webauthn_decoy_key is not None
        webauthn_login = NativeWebAuthnLoginService(
            webauthn=webauthn_auth,
            identities=webauthn_store,
            decoy_key=webauthn_decoy_key,
        )

    return create_app(
        session_factory=session_factory,
        subject_resolver=runtime.subject_resolver,
        staff_invitation_delivery=staff_invitation_delivery,
        staff_invitation_accept_url=staff_invitation_accept_url,
        actor_resolver=AgentPolicyActorResolver(
            DelegatedAgentActorResolver(
                runtime.actor_resolver,
                PostgresDelegationReader(session_factory),
            ),
            PostgresAgentPolicyReader(session_factory),
            PostgresAgentBudgetEnforcer(session_factory),
        ),
        slot_offer_ports=slot_offer_ports,
        appointment_option_signing_key=appointment_option_signing_key,
        appointment_option_codec=appointment_option_codec,
        identity_exchange_fingerprint_key=identity_exchange_fingerprint_key,
        tenant_capability_policy=tenant_capability_policy,
        operator_actor_resolver=operator_actor_resolver,
        operator_capability_source=operator_capability_source,
        native_auth_service=runtime.service,
        native_session_authenticator=runtime.authenticator,
        native_identity_authority_id=native_identity_authority_id,
        native_recovery_codes=NativeRecoveryCodeService(
            store=PostgresRecoveryCodeStore(session_factory),
            recovery_cooldown=native_recovery_cooldown,
        ),
        native_passkey_enrollment=(
            None
            if webauthn_policy is None
            else NativePasskeyEnrollmentService(
                policy=webauthn_policy, store=PostgresPasskeyEnrollmentStore(session_factory)
            )
        ),
        native_passkey_store=PostgresPasskeyEnrollmentStore(session_factory),
        native_recovery_cooldown=native_recovery_cooldown,
        native_sign_in_codes=NativeSignInCodeService(
            store=PostgresSignInCodeStore(session_factory),
            key=None if native_sign_in_code_key is None else SignInCodeKey(native_sign_in_code_key),
        ),
        native_password_set=NativePasswordSetService(
            store=PostgresNativePasswordSetStore(session_factory)
        ),
        native_recovery_addresses=NativeRecoveryAddressService(
            store=PostgresNativeRecoveryAddressStore(session_factory),
            messenger=native_recovery_messenger,
        ),
        native_webauthn_login=webauthn_login,
        native_webauthn_auth=webauthn_auth,
        native_webauthn_credentials=(
            None
            if webauthn_store is None or webauthn_policy is None
            else NativeWebAuthnCredentialService(
                store=webauthn_store, default_rp_id=webauthn_policy.rp_id
            )
        ),
        native_webauthn_action=(
            None
            if webauthn_store is None or webauthn_policy is None
            else NativeWebAuthnActionProofService(policy=webauthn_policy, store=webauthn_store)
        ),
        identity_link_verifier=identity_link_verifier,
        provider_callback_authenticator=provider_callback_authenticator,
    )
