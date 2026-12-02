from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from request_engine.platform.db.native_login_email_store import attach_login_email
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_human_auth import (
    NativeEnrollmentOutcome,
    NativeEnrollmentOutcomeInvalid,
    NativeHumanAuthStore,
    NativePasswordCredentialSnapshot,
    NativeSessionPasswordCredential,
)
from request_engine.platform.security.native_login_email import LoginEmailSource
from request_engine.platform.security.native_session import (
    NativeCredentialStatus,
    NativeIdentityStatus,
)

_CREDENTIAL_READERS = frozenset(
    {"read_native_password_credential", "read_native_password_credential_for_sign_in"}
)


class PostgresNativeHumanAuthStore(NativeHumanAuthStore):
    """Persist Native HUMAN auth through request_auth SECURITY DEFINER functions."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def read_password_credential(
        self, *, identity_authority_id: UUID, login_handle: str
    ) -> NativePasswordCredentialSnapshot | None:
        return await self._read_credential(
            "read_native_password_credential", identity_authority_id, login_handle
        )

    async def read_password_credential_for_sign_in(
        self, *, identity_authority_id: UUID, sign_in_name: str
    ) -> NativePasswordCredentialSnapshot | None:
        # Login handle first, then login email (ADR 0029); one query either way.
        return await self._read_credential(
            "read_native_password_credential_for_sign_in", identity_authority_id, sign_in_name
        )

    async def _read_credential(
        self, function: str, identity_authority_id: UUID, name: str
    ) -> NativePasswordCredentialSnapshot | None:
        if function not in _CREDENTIAL_READERS:
            raise ValueError("unknown credential reader")
        async with self._session_factory() as session, session.begin():
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT native_identity_id, credential_id, verifier, "
                            "identity_status, credential_status, session_epoch, "
                            "identity_revision, credential_revision "
                            f"FROM request_auth.{function}(:identity_authority_id, :login_handle)"
                        ),
                        {"identity_authority_id": identity_authority_id, "login_handle": name},
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        return NativePasswordCredentialSnapshot(
            native_identity_id=UUID(str(row["native_identity_id"])),
            credential_id=UUID(str(row["credential_id"])),
            verifier=str(row["verifier"]),
            identity_status=NativeIdentityStatus(str(row["identity_status"])),
            credential_status=NativeCredentialStatus(str(row["credential_status"])),
            session_epoch=int(row["session_epoch"]),
            identity_revision=int(row["identity_revision"]),
            credential_revision=int(row["credential_revision"]),
        )

    async def create_identity(
        self,
        *,
        identity_authority_id: UUID,
        native_identity_id: UUID,
        login_handle: str,
        credential_id: UUID,
        verifier: str,
        login_email: str | None = None,
    ) -> NativeEnrollmentOutcome:
        try:
            value = await self._create_identity(
                identity_authority_id=identity_authority_id,
                native_identity_id=native_identity_id,
                login_handle=login_handle,
                credential_id=credential_id,
                verifier=verifier,
                login_email=login_email,
            )
        except DBAPIError as exc:
            # A handle equal to somebody's login email (ADR 0029 trigger) is a duplicate name.
            if str(getattr(exc.orig, "sqlstate", "")) == "23505":
                return NativeEnrollmentOutcome.DUPLICATE
            raise
        if value is True:
            return NativeEnrollmentOutcome.CREATED
        if value is False:
            return NativeEnrollmentOutcome.DUPLICATE
        if value is None:
            return NativeEnrollmentOutcome.AUTHORITY_UNAVAILABLE
        raise NativeEnrollmentOutcomeInvalid(f"unexpected create_native_identity result: {value!r}")

    async def _create_identity(
        self,
        *,
        identity_authority_id: UUID,
        native_identity_id: UUID,
        login_handle: str,
        credential_id: UUID,
        verifier: str,
        login_email: str | None,
    ) -> object:
        async with self._session_factory() as session, session.begin():
            value = (
                await session.execute(
                    text(
                        """
                        SELECT request_auth.create_native_identity(
                            :identity_authority_id,
                            :native_identity_id,
                            :login_handle,
                            :credential_id,
                            :verifier
                        )
                        """
                    ),
                    {
                        "identity_authority_id": identity_authority_id,
                        "native_identity_id": native_identity_id,
                        "login_handle": login_handle,
                        "credential_id": credential_id,
                        "verifier": verifier,
                    },
                )
            ).scalar_one()
            if value is True and login_email is not None:
                # Same transaction (ADR 0029): a taken alias rolls the identity back.
                await attach_login_email(
                    session,
                    native_identity_id=native_identity_id,
                    login_email=login_email,
                    source=LoginEmailSource.IDENTITY_ENROLLMENT,
                )
        return value

    async def create_session(
        self,
        *,
        native_identity_id: UUID,
        credential_id: UUID,
        session_id: UUID,
        token_digest: bytes,
        token_fingerprint: str,
        expires_at: datetime,
    ) -> bool:
        return await self._call_boolean(
            """
            SELECT request_auth.create_native_session(
                :native_identity_id,
                :credential_id,
                :session_id,
                :token_digest,
                :token_fingerprint,
                :expires_at
            )
            """,
            {
                "native_identity_id": native_identity_id,
                "credential_id": credential_id,
                "session_id": session_id,
                "token_digest": token_digest,
                "token_fingerprint": token_fingerprint,
                "expires_at": expires_at,
            },
        )

    async def revoke_session(
        self, *, native_identity_id: UUID, session_id: UUID, reason: str
    ) -> bool:
        return await self._call_boolean(
            "SELECT request_auth.revoke_native_session(:identity_id, :session_id, :reason)",
            {
                "identity_id": native_identity_id,
                "session_id": session_id,
                "reason": reason,
            },
        )

    async def revoke_all_sessions(self, *, native_identity_id: UUID, reason: str) -> bool:
        return await self._call_boolean(
            "SELECT request_auth.revoke_native_sessions(:identity_id, :reason)",
            {"identity_id": native_identity_id, "reason": reason},
        )

    async def rotate_password(
        self,
        *,
        native_identity_id: UUID,
        expected_credential_id: UUID,
        new_credential_id: UUID,
        new_verifier: str,
        reason: str,
    ) -> bool:
        return await self._call_boolean(
            """
            SELECT request_auth.rotate_native_password(
                :identity_id,
                :expected_credential_id,
                :new_credential_id,
                :new_verifier,
                :reason
            )
            """,
            {
                "identity_id": native_identity_id,
                "expected_credential_id": expected_credential_id,
                "new_credential_id": new_credential_id,
                "new_verifier": new_verifier,
                "reason": reason,
            },
        )

    async def disable_identity(self, *, native_identity_id: UUID, reason: str) -> bool:
        return await self._call_boolean(
            "SELECT request_auth.disable_native_identity(:identity_id, :reason)",
            {"identity_id": native_identity_id, "reason": reason},
        )

    async def create_recovery_intent(
        self,
        *,
        native_identity_id: UUID,
        recovery_id: UUID,
        token_digest: bytes,
        token_fingerprint: str,
        expires_at: datetime,
    ) -> bool:
        return await self._call_boolean(
            """
            SELECT request_auth.create_native_recovery_intent(
                :identity_id,
                :recovery_id,
                :token_digest,
                :token_fingerprint,
                :expires_at
            )
            """,
            {
                "identity_id": native_identity_id,
                "recovery_id": recovery_id,
                "token_digest": token_digest,
                "token_fingerprint": token_fingerprint,
                "expires_at": expires_at,
            },
        )

    async def consume_recovery_intent(
        self,
        *,
        recovery_id: UUID,
        token_digest: bytes,
        new_credential_id: UUID,
        new_verifier: str,
    ) -> UUID | None:
        async with self._session_factory() as session, session.begin():
            value = (
                await session.execute(
                    text(
                        """
                        SELECT request_auth.consume_native_recovery_intent(
                            :recovery_id,
                            :token_digest,
                            :new_credential_id,
                            :new_verifier
                        )
                        """
                    ),
                    {
                        "recovery_id": recovery_id,
                        "token_digest": token_digest,
                        "new_credential_id": new_credential_id,
                        "new_verifier": new_verifier,
                    },
                )
            ).scalar_one()
        if value is None:
            return None
        return UUID(str(value))

    async def read_credential_verifier(self, *, credential_id: UUID) -> str | None:
        async with self._session_factory() as session, session.begin():
            value = (
                await session.execute(
                    text(
                        """
                        SELECT request_auth.read_native_credential_verifier(:credential_id)
                        """
                    ),
                    {"credential_id": credential_id},
                )
            ).scalar_one_or_none()
        if value is None:
            return None
        return str(value)

    async def rehash_password_verifier(
        self,
        *,
        credential_id: UUID,
        native_identity_id: UUID,
        new_verifier: str,
    ) -> bool:
        return await self._call_boolean(
            """
            SELECT request_auth.rehash_native_password_verifier(
                :credential_id, :native_identity_id, :new_verifier
            )
            """,
            {
                "credential_id": credential_id,
                "native_identity_id": native_identity_id,
                "new_verifier": new_verifier,
            },
        )

    async def reauthenticate_session(
        self, *, session_id: UUID, credential_id: UUID, expected_verifier: str
    ) -> datetime | None:
        async with self._session_factory() as session, session.begin():
            value = (
                await session.execute(
                    text(
                        """
                        SELECT request_auth.reauthenticate_native_session(
                            :session_id, :credential_id, :expected_verifier
                        )
                        """
                    ),
                    {
                        "session_id": session_id,
                        "credential_id": credential_id,
                        "expected_verifier": expected_verifier,
                    },
                )
            ).scalar_one_or_none()
        if value is None:
            return None
        if not isinstance(value, datetime):
            raise RuntimeError("native session reauthentication did not return a timestamp")
        return value

    async def read_session_password_credential(
        self, *, session_id: UUID
    ) -> NativeSessionPasswordCredential | None:
        async with self._session_factory() as session, session.begin():
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT credential_id, native_identity_id, verifier "
                            "FROM request_auth.read_native_session_password_credential(:session_id)"
                        ),
                        {"session_id": session_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        return NativeSessionPasswordCredential(
            credential_id=UUID(str(row["credential_id"])),
            native_identity_id=UUID(str(row["native_identity_id"])),
            verifier=str(row["verifier"]),
        )

    async def _call_boolean(self, statement: str, parameters: dict[str, object]) -> bool:
        async with self._session_factory() as session, session.begin():
            value = (await session.execute(text(statement), parameters)).scalar_one()
        return bool(value)
