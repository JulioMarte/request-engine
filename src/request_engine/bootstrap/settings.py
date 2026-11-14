"""Runtime settings for Request Engine process composition.

Business/domain code must not import runtime settings directly. Entrypoints and the
composition root translate configuration into explicit dependencies.
"""

from pathlib import Path
from uuid import UUID

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

from request_engine.platform.security.webauthn import (
    WebAuthnPolicy,
    parse_origin_rp_ids,
)


class HttpSettings(BaseSettings):
    """Explicit deployment configuration; no privileged or development defaults."""

    model_config = SettingsConfigDict(
        env_prefix="REQUEST_ENGINE_", extra="ignore", hide_input_in_errors=True
    )

    database_url: SecretStr
    native_identity_authority_id: UUID
    appointment_option_signing_key: SecretStr | None = None
    identity_exchange_fingerprint_key: SecretStr
    webauthn_decoy_key: SecretStr
    webauthn_rp_id: str = "localhost"
    webauthn_rp_name: str = "Request Engine"
    webauthn_allowed_origins: str = "https://localhost"
    # ADR 0024: explicit "origin=rp_id,origin=rp_id" allowlist; each listed browser origin
    # uses its own relying party. Origins only in webauthn_allowed_origins keep rp_id.
    webauthn_origins: str | None = None
    # ADR 0026: hours an account stays restricted after a recovery by email before the
    # recovery can be completed (authority-changing operations stay refused). 0 disables.
    native_recovery_cooldown_hours: int = Field(default=24, ge=0, le=720)
    # ADR 0027: HMAC key (>= 32 bytes) for WhatsApp sign-in codes, shared with the control
    # plane and the worker. Unset: the sign-in code routes answer 503.
    native_sign_in_code_key: SecretStr | None = None
    database_probe_timeout_seconds: float = Field(default=5, gt=0, le=30)
    # Optional: without it the provider-event callback route is not mounted.
    provider_callback_secret: SecretStr | None = None
    provider_callback_max_skew_seconds: int = Field(default=300, ge=1, le=900)

    @field_validator("database_url")
    @classmethod
    def validate_runtime_database(cls, value: SecretStr) -> SecretStr:
        url = make_url(value.get_secret_value())
        if url.drivername not in {"postgresql+asyncpg", "postgresql+psycopg"}:
            raise ValueError("an asynchronous PostgreSQL URL is required")
        if not url.username or url.username in {"postgres", "request_engine"}:
            raise ValueError("HTTP requires a dedicated least-privilege runtime login")
        return value

    @field_validator("webauthn_rp_id", "webauthn_rp_name", "webauthn_allowed_origins")
    @classmethod
    def validate_webauthn_setting(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("WebAuthn relying-party settings cannot be empty")
        return value

    @field_validator("webauthn_origins")
    @classmethod
    def validate_webauthn_origins(cls, value: str | None) -> str | None:
        if value is not None:
            parse_origin_rp_ids(value)
        return value

    @field_validator(
        "appointment_option_signing_key",
        "identity_exchange_fingerprint_key",
        "webauthn_decoy_key",
        "provider_callback_secret",
        "native_sign_in_code_key",
    )
    @classmethod
    def validate_signing_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value().encode()) < 32:
            raise ValueError("signing keys must contain at least 32 bytes")
        return value


class PlatformControlSettings(BaseSettings):
    """Explicit private-plane deployment; never inherits public-server defaults."""

    model_config = SettingsConfigDict(
        env_prefix="REQUEST_ENGINE_", extra="ignore", hide_input_in_errors=True
    )
    database_url: SecretStr
    platform_read_database_url: SecretStr
    platform_control_database_url: SecretStr
    native_identity_authority_id: UUID
    webauthn_decoy_key: SecretStr
    database_probe_timeout_seconds: float = Field(default=5, gt=0, le=30)
    webauthn_rp_id: str = "localhost"
    webauthn_rp_name: str = "Request Engine"
    webauthn_allowed_origins: str = "https://localhost"
    # ADR 0024: explicit "origin=rp_id,origin=rp_id" allowlist; each listed browser origin
    # uses its own relying party. Origins only in webauthn_allowed_origins keep rp_id.
    webauthn_origins: str | None = None
    # ADR 0026: hours an account stays restricted after a recovery by email before the
    # recovery can be completed (authority-changing operations stay refused). 0 disables.
    native_recovery_cooldown_hours: int = Field(default=24, ge=0, le=720)
    # ADR 0027: HMAC key (>= 32 bytes) for WhatsApp sign-in codes, shared with the control
    # plane and the worker. Unset: the sign-in code routes answer 503.
    native_sign_in_code_key: SecretStr | None = None
    recovery_certification_file: Path | None = None

    @field_validator("webauthn_rp_id", "webauthn_rp_name", "webauthn_allowed_origins")
    @classmethod
    def validate_webauthn_setting(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("WebAuthn relying-party settings cannot be empty")
        return value

    @field_validator("webauthn_origins")
    @classmethod
    def validate_webauthn_origins(cls, value: str | None) -> str | None:
        if value is not None:
            parse_origin_rp_ids(value)
        return value

    @field_validator("native_sign_in_code_key")
    @classmethod
    def validate_sign_in_code_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value().encode()) < 32:
            raise ValueError("the sign-in code key must contain at least 32 bytes")
        return value

    @field_validator("webauthn_decoy_key")
    @classmethod
    def validate_webauthn_decoy_key(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value().encode()) < 32:
            raise ValueError("the WebAuthn decoy key must contain at least 32 bytes")
        return value

    @field_validator("database_url", "platform_read_database_url", "platform_control_database_url")
    @classmethod
    def validate_database(cls, value: SecretStr) -> SecretStr:
        url = make_url(value.get_secret_value())
        if not url.host or not url.database:
            raise ValueError("private database URLs require an explicit host and database")
        routing_overrides = {
            "host",
            "port",
            "dbname",
            "database",
            "user",
            "username",
            "service",
            "servicefile",
            "options",
            "server_settings",
        }
        if routing_overrides.intersection(url.query):
            raise ValueError("private database URLs cannot override endpoint or session identity")
        return HttpSettings.validate_runtime_database(value)


def webauthn_policy(
    settings: HttpSettings | PlatformControlSettings,
) -> WebAuthnPolicy:
    """Relying parties of this deployment: legacy origins -> rp_id, plus the explicit map."""

    return WebAuthnPolicy(
        rp_id=settings.webauthn_rp_id,
        rp_name=settings.webauthn_rp_name,
        allowed_origins=frozenset(
            origin.strip()
            for origin in settings.webauthn_allowed_origins.split(",")
            if origin.strip()
        ),
        origin_rp_ids=parse_origin_rp_ids(settings.webauthn_origins or ""),
    )
