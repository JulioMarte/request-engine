from collections.abc import Awaitable, Callable
from datetime import timedelta
from uuid import UUID

from fastapi import FastAPI, Request, Response

from request_engine.entrypoints.http.error_handlers import add_global_error_handlers
from request_engine.entrypoints.http.instance_setup import install_instance_setup_http
from request_engine.entrypoints.http.native_auth import create_native_auth_router
from request_engine.entrypoints.http.native_runtime import (
    build_native_auth_runtime,
    resolve_webauthn_decoy_key,
)
from request_engine.modules.platform_configuration.api.deployment_http import (
    install_deployment_recovery_http,
)
from request_engine.modules.platform_configuration.api.http import (
    PlatformDeploymentReadinessFacts,
    SmtpConfigurationValidator,
    SmtpProviderTester,
    install_platform_configuration_http,
)
from request_engine.modules.tenancy.api.controller_policy_adoption_platform import (
    install_platform_controller_policy_adoption_http,
)
from request_engine.modules.tenancy.api.identity_recovery import (
    install_identity_recovery_http,
)
from request_engine.modules.tenancy.api.native_platform_provisioning import (
    install_native_platform_provisioning_http,
)
from request_engine.modules.tenancy.api.platform_account_invitations import (
    AccountInvitationMailer,
    install_platform_account_invitations_http,
)
from request_engine.modules.tenancy.api.platform_action_proofs import (
    create_platform_action_proof_router,
)
from request_engine.modules.tenancy.api.platform_native_identity_management import (
    install_native_identity_management_http,
)
from request_engine.modules.tenancy.api.platform_organization_reads import (
    install_platform_organization_reads_http,
)
from request_engine.modules.tenancy.api.platform_owner_management import (
    install_platform_owner_management_http,
)
from request_engine.modules.tenancy.api.platform_owner_reads import (
    install_platform_owner_reads_http,
)
from request_engine.modules.tenancy.api.platform_provisioner_management import (
    install_native_platform_provisioner_management_http,
)
from request_engine.platform.db.instance_setup_store import PostgresInstanceSetupStore
from request_engine.platform.db.native_password_set_store import PostgresNativePasswordSetStore
from request_engine.platform.db.native_recovery_address_store import (
    PostgresNativeRecoveryAddressStore,
)
from request_engine.platform.db.native_sign_in_code_store import PostgresSignInCodeStore
from request_engine.platform.db.passkey_enrollment_store import PostgresPasskeyEnrollmentStore
from request_engine.platform.db.recovery_code_store import PostgresRecoveryCodeStore
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.db.webauthn_store import PostgresWebAuthnStore
from request_engine.platform.http.authentication_schema import install_authentication_schema
from request_engine.platform.http.request_budget import install_request_budget
from request_engine.platform.observability.p7_metrics import P7OperationalMetrics
from request_engine.platform.secrets.delivery import RecoverySecretDelivery
from request_engine.platform.secrets.platform_store import PlatformSecretStore
from request_engine.platform.security.execution_context import clear_actor_context
from request_engine.platform.security.http import request_correlation_id
from request_engine.platform.security.instance_setup import InstanceSetupService
from request_engine.platform.security.native_password_set import NativePasswordSetService
from request_engine.platform.security.native_recovery_addresses import (
    NativeRecoveryAddressService,
    NativeRecoveryMessenger,
)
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
from request_engine.platform.security.recovery_codes import (
    DEFAULT_RECOVERY_COOLDOWN,
    NativeRecoveryCodeService,
)
from request_engine.platform.security.webauthn import WebAuthnPolicy

_DEFAULT_WEBAUTHN_POLICY = WebAuthnPolicy(
    rp_id="localhost",
    rp_name="Request Engine",
    allowed_origins=frozenset({"https://localhost"}),
)


def create_platform_control_app(
    *,
    auth_session_factory: SessionFactory,
    platform_read_session_factory: SessionFactory,
    platform_write_session_factory: SessionFactory,
    native_authority_id: UUID,
    recovery_delivery: RecoverySecretDelivery | None = None,
    native_recovery_messenger: NativeRecoveryMessenger | None = None,
    platform_secret_store: PlatformSecretStore | None = None,
    appointment_signing_secret_store: PlatformSecretStore | None = None,
    smtp_validator: SmtpConfigurationValidator | None = None,
    smtp_tester: SmtpProviderTester | None = None,
    deployment_readiness: PlatformDeploymentReadinessFacts | None = None,
    operational_metrics: P7OperationalMetrics | None = None,
    webauthn_policy: WebAuthnPolicy | None = None,
    webauthn_decoy_key: bytes | None = None,
    account_invitation_mailer: AccountInvitationMailer | None = None,
    native_recovery_cooldown: timedelta = DEFAULT_RECOVERY_COOLDOWN,
    native_sign_in_code_key: bytes | None = None,
) -> FastAPI:
    """Explicit private control-plane composition; caller owns pool lifecycles."""
    runtime = build_native_auth_runtime(
        auth_session_factory,
        platform_session_factory=platform_read_session_factory,
    )
    if runtime.platform_actor_resolver is None:
        raise RuntimeError("Platform control requires an explicit authority read connection")
    webauthn_store = PostgresWebAuthnStore(auth_session_factory)
    webauthn_auth = NativeWebAuthnAuthService(
        policy=webauthn_policy or _DEFAULT_WEBAUTHN_POLICY,
        store=webauthn_store,
        code_session_passkey_cooldown=native_recovery_cooldown,
    )
    webauthn_login = NativeWebAuthnLoginService(
        webauthn=webauthn_auth,
        identities=webauthn_store,
        decoy_key=resolve_webauthn_decoy_key(webauthn_decoy_key),
    )
    recovery_codes = NativeRecoveryCodeService(
        store=PostgresRecoveryCodeStore(auth_session_factory),
        recovery_cooldown=native_recovery_cooldown,
    )
    app = FastAPI(title="Request Engine platform control", version="1.0.0")
    install_request_budget(app, session_factory=auth_session_factory)

    async def uncached_control_response(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        correlation_id = request_correlation_id(request)
        try:
            response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Correlation-ID"] = str(correlation_id)
            return response
        finally:
            clear_actor_context()

    app.middleware("http")(uncached_control_response)
    add_global_error_handlers(app)
    app.include_router(
        create_native_auth_router(
            service=runtime.service,
            authenticator=runtime.authenticator,
            identity_authority_id=native_authority_id,
            webauthn_login=webauthn_login,
            webauthn_auth=webauthn_auth,
            recovery_codes=recovery_codes,
            recovery_addresses=NativeRecoveryAddressService(
                store=PostgresNativeRecoveryAddressStore(auth_session_factory),
                messenger=native_recovery_messenger,
            ),
            webauthn_credentials=NativeWebAuthnCredentialService(
                store=webauthn_store,
                default_rp_id=(webauthn_policy or _DEFAULT_WEBAUTHN_POLICY).rp_id,
            ),
            allow_identity_enrollment=False,
            # `recovery-readiness` reports `has_password` and verified recovery addresses
            # (ADR 0026 §9, ADR 0028) only with the sign-in methods reader; without it the
            # app (which reads this plane) could not tell a password-less account apart.
            # No passkey enrollment ceremonies here, so no recovery-by-passkey routes.
            passkey_store=PostgresPasskeyEnrollmentStore(auth_session_factory),
            recovery_cooldown=native_recovery_cooldown,
            sign_in_codes=NativeSignInCodeService(
                store=PostgresSignInCodeStore(auth_session_factory),
                key=(
                    None
                    if native_sign_in_code_key is None
                    else SignInCodeKey(native_sign_in_code_key)
                ),
            ),
            password_set=NativePasswordSetService(
                store=PostgresNativePasswordSetStore(auth_session_factory)
            ),
        )
    )
    install_native_platform_provisioning_http(
        app,
        session_factory=platform_write_session_factory,
        actor_resolver=runtime.platform_actor_resolver,
        native_authority_id=native_authority_id,
    )
    install_native_platform_provisioner_management_http(
        app,
        read_session_factory=platform_read_session_factory,
        write_session_factory=platform_write_session_factory,
        actor_resolver=runtime.platform_actor_resolver,
    )
    install_platform_owner_management_http(
        app,
        write_session_factory=platform_write_session_factory,
        actor_resolver=runtime.platform_actor_resolver,
        native_authority_id=native_authority_id,
    )
    install_platform_owner_reads_http(
        app,
        read_session_factory=platform_read_session_factory,
        actor_resolver=runtime.platform_actor_resolver,
    )
    install_identity_recovery_http(
        app,
        read_session_factory=platform_read_session_factory,
        write_session_factory=platform_write_session_factory,
        actor_resolver=runtime.platform_actor_resolver,
        delivery=recovery_delivery,
    )
    install_native_identity_management_http(
        app,
        read_session_factory=platform_read_session_factory,
        write_session_factory=platform_write_session_factory,
        actor_resolver=runtime.platform_actor_resolver,
        native_auth_service=runtime.service,
        native_authority_id=native_authority_id,
    )
    install_platform_organization_reads_http(
        app,
        read_session_factory=platform_read_session_factory,
        actor_resolver=runtime.platform_actor_resolver,
    )
    install_platform_account_invitations_http(
        app,
        write_session_factory=platform_write_session_factory,
        read_session_factory=platform_read_session_factory,
        actor_resolver=runtime.platform_actor_resolver,
        mailer=account_invitation_mailer,
    )
    # ADR 0024: passkey approval bound to one exact platform action, resolved through
    # the same platform actor chain the approved command uses.
    app.include_router(
        create_platform_action_proof_router(
            authenticator=runtime.authenticator,
            service=NativeWebAuthnActionProofService(
                policy=webauthn_policy or _DEFAULT_WEBAUTHN_POLICY, store=webauthn_store
            ),
            platform_actor=runtime.platform_actor_resolver.resolve_platform_actor,
        )
    )
    install_platform_controller_policy_adoption_http(
        app,
        write_session_factory=platform_write_session_factory,
        read_session_factory=platform_read_session_factory,
        actor_resolver=runtime.platform_actor_resolver,
    )
    install_platform_configuration_http(
        app,
        read_session_factory=platform_read_session_factory,
        write_session_factory=platform_write_session_factory,
        actor_resolver=runtime.platform_actor_resolver,
        secret_store=platform_secret_store,
        appointment_signing_secret_store=appointment_signing_secret_store,
        smtp_validator=smtp_validator,
        smtp_tester=smtp_tester,
        deployment_readiness=deployment_readiness,
        operational_metrics=operational_metrics,
    )
    install_deployment_recovery_http(
        app,
        read_session_factory=platform_read_session_factory,
        write_session_factory=platform_write_session_factory,
        actor_resolver=runtime.platform_actor_resolver,
        secret_store=platform_secret_store,
    )
    install_instance_setup_http(
        app,
        service=InstanceSetupService(
            store=PostgresInstanceSetupStore(platform_write_session_factory),
            webauthn=webauthn_auth,
            recovery_codes=recovery_codes,
        ),
    )
    install_authentication_schema(
        app,
        scheme_name="NativeSessionBearer",
        description="Active native HUMAN session resolved through current platform authority.",
    )
    return app
