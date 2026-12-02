"""Passkey registration without a session, bound to one proof of entitlement (ADR 0026).

Three callers open this ceremony: an owner account invitation code, a staff invitation
proof and an emailed recovery proof. None of them has a native session yet, so the
ceremony is bound to the proof instead:

    begin  -> creation options (user verification required, discoverable credential,
              relying party of the reported origin) + a short-lived enrollment handle;
              only digests of the handle, the challenge and the proof are stored
    verify -> attestation checked in Python, outside any authoritative lock
    finish -> the proof's owner consumes the ceremony inside its own transaction
              (identity + passkey + session, or recovery + passkey + session)

This module never decides whether a proof is valid and never writes the consequence: it
verifies the WebAuthn part and hands the caller a ``VerifiedPasskeyEnrollment``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID, uuid4

from request_engine.platform.security.native_auth import (
    OpaqueTokenMaterial,
    SessionTokenInvalid,
    digest_opaque_secret,
    issue_opaque_token,
    parse_opaque_token,
)
from request_engine.platform.security.native_webauthn_auth import (
    WebAuthnCredentialRecord,
    active_credential_ids_for_rp,
    native_user_handle,
)
from request_engine.platform.security.webauthn import (
    WebAuthnInputError,
    WebAuthnPolicy,
    WebAuthnService,
    WebAuthnVerificationError,
    challenge_digest,
    extract_registration_challenge,
)

_DEFAULT_CEREMONY_TTL = timedelta(minutes=5)
_DEFAULT_SESSION_TTL = timedelta(hours=12)


class PasskeyEnrollmentPurpose(StrEnum):
    ACCOUNT_INVITATION = "account_invitation"
    STAFF_INVITATION = "staff_invitation"
    RECOVERY = "recovery"


class PasskeyEnrollmentError(RuntimeError):
    """Base class for session-less passkey enrollment failures."""


class PasskeyEnrollmentProofInvalid(PasskeyEnrollmentError):
    """The invitation or recovery proof is unknown, expired, revoked or already used."""


class PasskeyEnrollmentInvalid(PasskeyEnrollmentError):
    """The enrollment handle or the passkey response is invalid, expired or replayed."""


@dataclass(frozen=True, slots=True)
class PasskeyEnrollmentRecord:
    purpose: PasskeyEnrollmentPurpose
    binding_digest: bytes
    reference_id: UUID | None
    native_identity_id: UUID
    login_handle: str | None
    challenge_digest: bytes


@dataclass(frozen=True, slots=True)
class PasskeyEnrollmentStarted:
    public_key: Mapping[str, Any]
    enrollment_handle: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class VerifiedPasskeyEnrollment:
    """Everything a proof owner needs to finish the ceremony in its own transaction."""

    purpose: PasskeyEnrollmentPurpose
    enrollment_id: UUID
    handle_digest: bytes
    challenge_digest: bytes
    binding_digest: bytes
    reference_id: UUID | None
    native_identity_id: UUID
    login_handle: str | None
    credential_row_id: UUID
    credential_id: bytes
    public_key: bytes
    sign_count: int
    aaguid: str
    backup_eligible: bool
    backup_state: bool
    user_verified: bool
    rp_id: str
    friendly_name: str | None
    session: OpaqueTokenMaterial = field(repr=False)
    session_expires_at: datetime

    def sql_parameters(self) -> dict[str, Any]:
        """Bind parameters shared by the three ``request_auth`` completion functions."""

        return {
            "enrollment_id": self.enrollment_id,
            "handle_digest": self.handle_digest,
            "challenge_digest": self.challenge_digest,
            "credential_row_id": self.credential_row_id,
            "credential_id": self.credential_id,
            "public_key": self.public_key,
            "sign_count": self.sign_count,
            "aaguid": self.aaguid,
            "backup_eligible": self.backup_eligible,
            "backup_state": self.backup_state,
            "user_verified": self.user_verified,
            "rp_id": self.rp_id,
            "friendly_name": self.friendly_name,
            "session_id": self.session.token_id,
            "session_digest": self.session.digest,
            "session_fingerprint": self.session.fingerprint,
            "session_expires_at": self.session_expires_at,
        }


# Positional tail shared by the completion functions, after their own proof arguments.
PASSKEY_ENROLLMENT_SQL_ARGUMENTS = (
    "CAST(:enrollment_id AS uuid), CAST(:handle_digest AS bytea), "
    "CAST(:challenge_digest AS bytea), CAST(:credential_row_id AS uuid), "
    "CAST(:credential_id AS bytea), CAST(:public_key AS bytea), "
    "CAST(:sign_count AS bigint), CAST(:aaguid AS text), CAST(:backup_eligible AS boolean), "
    "CAST(:backup_state AS boolean), CAST(:user_verified AS boolean), CAST(:rp_id AS text), "
    "CAST(:friendly_name AS text), CAST(:session_id AS uuid), "
    "CAST(:session_digest AS bytea), CAST(:session_fingerprint AS text), "
    "CAST(:session_expires_at AS timestamptz)"
)
# SQLSTATE raised by request_auth.finalize_native_passkey_enrollment.
PASSKEY_ENROLLMENT_REJECTED_SQLSTATE = "REPK1"


class PasskeyEnrollmentStore(Protocol):
    async def begin(
        self,
        *,
        enrollment_id: UUID,
        purpose: PasskeyEnrollmentPurpose,
        binding_digest: bytes,
        reference_id: UUID | None,
        native_identity_id: UUID,
        login_handle: str | None,
        user_handle: bytes,
        handle_digest: bytes,
        challenge_digest: bytes,
        expires_at: datetime,
    ) -> bool: ...

    async def read(
        self, *, enrollment_id: UUID, handle_digest: bytes
    ) -> PasskeyEnrollmentRecord | None: ...

    async def recovery_identity(self, *, recovery_id: UUID, token_digest: bytes) -> UUID | None: ...

    async def read_credentials(
        self, *, native_identity_id: UUID
    ) -> tuple[WebAuthnCredentialRecord, ...]: ...


class NativePasskeyEnrollmentService:
    def __init__(
        self,
        *,
        policy: WebAuthnPolicy,
        store: PasskeyEnrollmentStore,
        webauthn: WebAuthnService | None = None,
        clock: Callable[[], datetime] | None = None,
        ceremony_ttl: timedelta = _DEFAULT_CEREMONY_TTL,
        session_ttl: timedelta = _DEFAULT_SESSION_TTL,
    ) -> None:
        if not timedelta(0) < ceremony_ttl <= timedelta(minutes=10):
            raise ValueError("ceremony_ttl must be > 0 and <= 10 minutes")
        if session_ttl <= timedelta(0):
            raise ValueError("session_ttl must be positive")
        self._policy = policy
        self._store = store
        self._webauthn = webauthn or WebAuthnService(policy)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._ceremony_ttl = ceremony_ttl
        self._session_ttl = session_ttl

    async def begin_for_invitation(
        self,
        *,
        purpose: PasskeyEnrollmentPurpose,
        binding_digest: bytes,
        reference_id: UUID | None,
        login_handle: str,
        origin: str | None,
    ) -> PasskeyEnrollmentStarted:
        """Open a ceremony for a new identity that will sign in as ``login_handle``."""

        if purpose is PasskeyEnrollmentPurpose.RECOVERY:
            raise ValueError("recovery ceremonies start from the recovery proof")
        return await self._begin(
            purpose=purpose,
            binding_digest=binding_digest,
            reference_id=reference_id,
            native_identity_id=uuid4(),
            login_handle=login_handle,
            user_name=login_handle,
            exclude_credential_ids=(),
            origin=origin,
        )

    async def begin_for_recovery(
        self, *, recovery_token: str, origin: str | None
    ) -> PasskeyEnrollmentStarted:
        """Open a ceremony for the identity an emailed recovery proof belongs to."""

        recovery_id, token_digest = parse_recovery_proof(recovery_token)
        native_identity_id = await self._store.recovery_identity(
            recovery_id=recovery_id, token_digest=token_digest
        )
        if native_identity_id is None:
            raise PasskeyEnrollmentProofInvalid("recovery proof is invalid")
        existing = await self._store.read_credentials(native_identity_id=native_identity_id)
        return await self._begin(
            purpose=PasskeyEnrollmentPurpose.RECOVERY,
            binding_digest=token_digest,
            reference_id=recovery_id,
            native_identity_id=native_identity_id,
            login_handle=None,
            user_name=f"native-{native_identity_id}",
            exclude_credential_ids=tuple(
                active_credential_ids_for_rp(
                    existing,
                    rp_id=self._webauthn.rp_id_for(origin),
                    default_rp_id=self._policy.rp_id,
                )
            ),
            origin=origin,
        )

    async def verify(
        self,
        *,
        purpose: PasskeyEnrollmentPurpose,
        binding_digest: bytes,
        enrollment_handle: str,
        credential: Mapping[str, Any],
        friendly_name: str | None,
    ) -> VerifiedPasskeyEnrollment:
        """Check the handle, the proof binding and the attestation; write nothing."""

        try:
            parsed = parse_opaque_token(enrollment_handle)
        except SessionTokenInvalid:
            raise PasskeyEnrollmentInvalid("enrollment handle is malformed") from None
        handle_digest = digest_opaque_secret(parsed.secret)
        record = await self._store.read(enrollment_id=parsed.token_id, handle_digest=handle_digest)
        if (
            record is None
            or record.purpose is not purpose
            or record.binding_digest != binding_digest
        ):
            raise PasskeyEnrollmentInvalid("enrollment handle is invalid or expired")
        try:
            challenge = extract_registration_challenge(credential)
            if challenge_digest(challenge) != record.challenge_digest:
                raise PasskeyEnrollmentInvalid("passkey response belongs to another ceremony")
            verified = self._webauthn.verify_registration(
                credential=credential, expected_challenge=challenge
            )
        except (WebAuthnVerificationError, WebAuthnInputError):
            raise PasskeyEnrollmentInvalid("passkey response was rejected") from None
        if not verified.user_verified or not verified.rp_id:
            raise PasskeyEnrollmentInvalid("passkey response lacks user verification")
        return VerifiedPasskeyEnrollment(
            purpose=purpose,
            enrollment_id=parsed.token_id,
            handle_digest=handle_digest,
            challenge_digest=record.challenge_digest,
            binding_digest=binding_digest,
            reference_id=record.reference_id,
            native_identity_id=record.native_identity_id,
            login_handle=record.login_handle,
            credential_row_id=uuid4(),
            credential_id=verified.credential_id,
            public_key=verified.public_key,
            sign_count=verified.sign_count,
            aaguid=verified.aaguid,
            backup_eligible=verified.backup_eligible,
            backup_state=verified.backup_state,
            user_verified=verified.user_verified,
            rp_id=verified.rp_id,
            friendly_name=friendly_name,
            session=issue_opaque_token(),
            session_expires_at=self._now() + self._session_ttl,
        )

    async def _begin(
        self,
        *,
        purpose: PasskeyEnrollmentPurpose,
        binding_digest: bytes,
        reference_id: UUID | None,
        native_identity_id: UUID,
        login_handle: str | None,
        user_name: str,
        exclude_credential_ids: tuple[bytes, ...],
        origin: str | None,
    ) -> PasskeyEnrollmentStarted:
        user_handle = native_user_handle(native_identity_id)
        options = self._webauthn.begin_registration(
            user_handle=user_handle,
            user_name=user_name,
            exclude_credential_ids=exclude_credential_ids,
            origin=origin,
        )
        handle = issue_opaque_token()
        expires_at = self._now() + self._ceremony_ttl
        created = await self._store.begin(
            enrollment_id=handle.token_id,
            purpose=purpose,
            binding_digest=binding_digest,
            reference_id=reference_id,
            native_identity_id=native_identity_id,
            login_handle=login_handle,
            user_handle=user_handle,
            handle_digest=handle.digest,
            challenge_digest=challenge_digest(options.challenge),
            expires_at=expires_at,
        )
        if not created:
            raise PasskeyEnrollmentProofInvalid("enrollment proof is invalid")
        return PasskeyEnrollmentStarted(
            public_key=options.public_key,
            enrollment_handle=handle.raw_token,
            expires_at=expires_at,
        )

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("passkey enrollment clock must return an aware datetime")
        return value.astimezone(UTC)


def parse_recovery_proof(recovery_token: str) -> tuple[UUID, bytes]:
    """Recovery intent id and proof digest of an emailed recovery token."""

    try:
        parsed = parse_opaque_token(recovery_token)
    except SessionTokenInvalid:
        raise PasskeyEnrollmentProofInvalid("recovery proof is malformed") from None
    return parsed.token_id, digest_opaque_secret(parsed.secret)


__all__ = [
    "PASSKEY_ENROLLMENT_REJECTED_SQLSTATE",
    "PASSKEY_ENROLLMENT_SQL_ARGUMENTS",
    "NativePasskeyEnrollmentService",
    "PasskeyEnrollmentError",
    "PasskeyEnrollmentInvalid",
    "PasskeyEnrollmentProofInvalid",
    "PasskeyEnrollmentPurpose",
    "PasskeyEnrollmentRecord",
    "PasskeyEnrollmentStarted",
    "PasskeyEnrollmentStore",
    "VerifiedPasskeyEnrollment",
    "parse_recovery_proof",
]
