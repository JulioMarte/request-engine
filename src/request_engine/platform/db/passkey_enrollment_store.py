"""Session-less passkey enrollment persistence through ``request_auth`` (ADR 0026).

The runtime login has no table authority over ceremonies, identities, credentials or
sessions: every read and write goes through a narrow SECURITY DEFINER function, and each
completion is one statement in one transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from request_engine.platform.db.native_login_email_store import read_login_email
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.db.webauthn_store import PostgresWebAuthnStore
from request_engine.platform.security.native_passkey_enrollment import (
    PASSKEY_ENROLLMENT_REJECTED_SQLSTATE,
    PASSKEY_ENROLLMENT_SQL_ARGUMENTS,
    PasskeyEnrollmentInvalid,
    PasskeyEnrollmentProofInvalid,
    PasskeyEnrollmentPurpose,
    PasskeyEnrollmentRecord,
    VerifiedPasskeyEnrollment,
)
from request_engine.platform.security.native_webauthn_auth import WebAuthnCredentialRecord


class PasskeyEnrollmentLoginUnavailable(RuntimeError):
    """The chosen login handle already belongs to an identity."""


class PasskeyEnrollmentAuthorityUnavailable(RuntimeError):
    """The native identity authority cannot accept new identities."""


@dataclass(frozen=True, slots=True)
class NativeIdentityRecovered:
    """The durable «account recovered» fact, as returned to the caller that completed it."""

    native_identity_id: UUID
    login_handle: str
    recovery_epoch: int
    recovered_at: datetime
    recovery_fact_id: UUID


@dataclass(frozen=True, slots=True)
class NativeSignInMethods:
    has_password: bool
    active_passkeys: int
    verified_recovery_addresses: int
    login_email: str | None = None  # ADR 0029


class PostgresPasskeyEnrollmentStore:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory
        self._credentials = PostgresWebAuthnStore(session_factory)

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
    ) -> bool:
        async with self._session_factory() as session, session.begin():
            created = await session.scalar(
                text(
                    "SELECT request_auth.begin_native_passkey_enrollment("
                    "CAST(:id AS uuid), CAST(:purpose AS text), CAST(:binding AS bytea), "
                    "CAST(:reference AS uuid), CAST(:identity AS uuid), CAST(:login AS text), "
                    "CAST(:user_handle AS bytea), CAST(:handle AS bytea), "
                    "CAST(:challenge AS bytea), CAST(:expires_at AS timestamptz))"
                ),
                {
                    "id": enrollment_id,
                    "purpose": purpose.value,
                    "binding": binding_digest,
                    "reference": reference_id,
                    "identity": native_identity_id,
                    "login": login_handle,
                    "user_handle": user_handle,
                    "handle": handle_digest,
                    "challenge": challenge_digest,
                    "expires_at": expires_at,
                },
            )
        return bool(created)

    async def read(
        self, *, enrollment_id: UUID, handle_digest: bytes
    ) -> PasskeyEnrollmentRecord | None:
        async with self._session_factory() as session, session.begin():
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT purpose, binding_digest, reference_id, native_identity_id, "
                            "login_handle, challenge_digest "
                            "FROM request_auth.read_native_passkey_enrollment("
                            "CAST(:id AS uuid), CAST(:handle AS bytea))"
                        ),
                        {"id": enrollment_id, "handle": handle_digest},
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        return PasskeyEnrollmentRecord(
            purpose=PasskeyEnrollmentPurpose(str(row["purpose"])),
            binding_digest=bytes(row["binding_digest"]),
            reference_id=None if row["reference_id"] is None else UUID(str(row["reference_id"])),
            native_identity_id=UUID(str(row["native_identity_id"])),
            login_handle=None if row["login_handle"] is None else str(row["login_handle"]),
            challenge_digest=bytes(row["challenge_digest"]),
        )

    async def recovery_identity(self, *, recovery_id: UUID, token_digest: bytes) -> UUID | None:
        async with self._session_factory() as session, session.begin():
            value = await session.scalar(
                text(
                    "SELECT request_auth.read_native_recovery_intent_identity("
                    "CAST(:recovery AS uuid), CAST(:digest AS bytea))"
                ),
                {"recovery": recovery_id, "digest": token_digest},
            )
        return None if value is None else UUID(str(value))

    async def read_credentials(
        self, *, native_identity_id: UUID
    ) -> tuple[WebAuthnCredentialRecord, ...]:
        return await self._credentials.read_credentials(native_identity_id=native_identity_id)

    async def enroll_staff_invitee(
        self, *, identity_authority_id: UUID, verified: VerifiedPasskeyEnrollment
    ) -> UUID:
        """Create the invitee's identity with its first passkey and session, atomically."""

        if verified.reference_id is None or verified.login_handle is None:
            raise PasskeyEnrollmentInvalid("staff enrollment ceremony is incomplete")
        try:
            async with self._session_factory() as session, session.begin():
                value = await session.scalar(
                    text(
                        "SELECT request_auth.enroll_staff_invitee_with_passkey("
                        "CAST(:authority AS uuid), CAST(:invitation AS uuid), "
                        "CAST(:binding AS bytea), CAST(:identity AS uuid), "
                        f"CAST(:login AS text), {PASSKEY_ENROLLMENT_SQL_ARGUMENTS})"
                    ),
                    {
                        "authority": identity_authority_id,
                        "invitation": verified.reference_id,
                        "binding": verified.binding_digest,
                        "identity": verified.native_identity_id,
                        "login": verified.login_handle,
                        **verified.sql_parameters(),
                    },
                )
        except DBAPIError as exc:
            raise_passkey_enrollment_error(exc)
            raise
        if value is None:
            raise PasskeyEnrollmentProofInvalid("staff invitation is invalid or no longer pending")
        return UUID(str(value))

    async def recover(
        self, *, recovery_id: UUID, verified: VerifiedPasskeyEnrollment
    ) -> NativeIdentityRecovered:
        """Consume the recovery proof and register the new passkey, atomically."""

        try:
            async with self._session_factory() as session, session.begin():
                row = (
                    (
                        await session.execute(
                            text(
                                "SELECT recovered_identity_id, recovered_login_handle, "
                                "recovered_epoch, recovered_at, recovery_fact_id "
                                "FROM request_auth.recover_native_identity_with_passkey("
                                "CAST(:recovery AS uuid), CAST(:binding AS bytea), "
                                f"{PASSKEY_ENROLLMENT_SQL_ARGUMENTS})"
                            ),
                            {
                                "recovery": recovery_id,
                                "binding": verified.binding_digest,
                                **verified.sql_parameters(),
                            },
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
        except DBAPIError as exc:
            raise_passkey_enrollment_error(exc)
            raise
        if row is None:
            raise PasskeyEnrollmentProofInvalid("recovery proof is invalid or already used")
        return NativeIdentityRecovered(
            native_identity_id=UUID(str(row["recovered_identity_id"])),
            login_handle=str(row["recovered_login_handle"]),
            recovery_epoch=int(row["recovered_epoch"]),
            recovered_at=row["recovered_at"],
            recovery_fact_id=UUID(str(row["recovery_fact_id"])),
        )

    async def sign_in_methods(self, *, native_identity_id: UUID) -> NativeSignInMethods | None:
        async with self._session_factory() as session, session.begin():
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT has_password, active_passkeys, verified_recovery_addresses "
                            "FROM request_auth.read_native_sign_in_methods("
                            "CAST(:identity AS uuid))"
                        ),
                        {"identity": native_identity_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            login_email = (
                None
                if row is None
                else await read_login_email(session, native_identity_id=native_identity_id)
            )
        if row is None:
            return None
        return NativeSignInMethods(
            has_password=bool(row["has_password"]),
            active_passkeys=int(row["active_passkeys"]),
            verified_recovery_addresses=int(row["verified_recovery_addresses"]),
            login_email=login_email,
        )


def raise_passkey_enrollment_error(exc: DBAPIError) -> None:
    """Translate the completion functions' SQLSTATEs; returns when ``exc`` is something else."""

    state = str(getattr(exc.orig, "sqlstate", ""))
    if state == PASSKEY_ENROLLMENT_REJECTED_SQLSTATE:
        raise PasskeyEnrollmentInvalid("passkey enrollment was rejected") from None
    if state == "23505":
        raise PasskeyEnrollmentLoginUnavailable("login handle is unavailable") from None
    if state == "55000":
        raise PasskeyEnrollmentAuthorityUnavailable("native authority unavailable") from None


__all__ = [
    "NativeIdentityRecovered",
    "NativeSignInMethods",
    "PasskeyEnrollmentAuthorityUnavailable",
    "PasskeyEnrollmentLoginUnavailable",
    "PostgresPasskeyEnrollmentStore",
    "raise_passkey_enrollment_error",
]
