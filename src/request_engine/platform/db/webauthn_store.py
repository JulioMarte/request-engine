"""Least-privilege WebAuthn credential/challenge persistence (ADR 0014 §5.5).

The runtime app login reaches WebAuthn state only through the narrow
``request_auth`` functions; it has no direct table authority. Public credential
material crosses this boundary, never an authenticator private key.

Challenge finalization is coupled to its authoritative consequence in a single
``request_auth`` transaction: verification happens in Python outside any lock and
only the trusted finalization consumes the challenge while writing the credential,
session or step-up fact.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text

from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_webauthn_action import ActionChallengeScope
from request_engine.platform.security.native_webauthn_auth import (
    SessionPasskeyRegistration,
    WebAuthnChallengeScope,
    WebAuthnCredentialRecord,
)
from request_engine.platform.security.native_webauthn_credentials import OwnWebAuthnCredential


class PostgresWebAuthnStore:
    """Store and consume WebAuthn credentials/challenges through ``request_auth``."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def create_challenge(
        self,
        *,
        challenge_id: UUID,
        purpose: str,
        challenge_digest: bytes,
        expires_at: datetime,
        native_identity_id: UUID | None = None,
        session_id: UUID | None = None,
        setup_session_id: UUID | None = None,
        user_handle: bytes | None = None,
    ) -> bool:
        async with self._session_factory() as session, session.begin():
            created = await session.scalar(
                text(
                    """
                    SELECT request_auth.create_webauthn_challenge_with_user_handle(
                        :challenge_id, :purpose, :native_identity_id, :session_id,
                        :setup_session_id, :challenge_digest, :expires_at, :user_handle
                    )
                    """
                ),
                {
                    "challenge_id": challenge_id,
                    "purpose": purpose,
                    "native_identity_id": native_identity_id,
                    "session_id": session_id,
                    "setup_session_id": setup_session_id,
                    "user_handle": user_handle,
                    "challenge_digest": challenge_digest,
                    "expires_at": expires_at,
                },
            )
        return created is True

    async def read_challenge(
        self, *, challenge_digest: bytes, purpose: str
    ) -> WebAuthnChallengeScope | None:
        async with self._session_factory() as session, session.begin():
            row = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT native_identity_id, session_id, setup_session_id, expires_at
                              FROM request_auth.read_webauthn_challenge(
                                  :challenge_digest, :purpose
                              )
                            """
                        ),
                        {"challenge_digest": challenge_digest, "purpose": purpose},
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        return WebAuthnChallengeScope(
            native_identity_id=_uuid_or_none(row["native_identity_id"]),
            session_id=_uuid_or_none(row["session_id"]),
            setup_session_id=_uuid_or_none(row["setup_session_id"]),
            expires_at=_timestamp(row["expires_at"], "challenge expiry"),
        )

    async def read_credential(self, *, credential_id: bytes) -> WebAuthnCredentialRecord | None:
        async with self._session_factory() as session, session.begin():
            row = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT id, native_identity_id, credential_id, public_key,
                                   sign_count, aaguid, backup_eligible, backup_state,
                                   user_verified, status, user_handle
                              FROM request_auth.read_webauthn_credential_for_assertion(
                                  :credential_id
                              )
                            """
                        ),
                        {"credential_id": credential_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        return _record(dict(row))

    async def read_active_webauthn_identity(
        self, *, identity_authority_id: UUID, login_handle: str
    ) -> UUID | None:
        async with self._session_factory() as session, session.begin():
            value = await session.scalar(
                text(
                    """
                    SELECT request_auth.read_active_webauthn_identity(
                        :identity_authority_id, :login_handle
                    )
                    """
                ),
                {
                    "identity_authority_id": identity_authority_id,
                    "login_handle": login_handle,
                },
            )
        return None if value is None else UUID(str(value))

    async def read_credentials(
        self, *, native_identity_id: UUID
    ) -> tuple[WebAuthnCredentialRecord, ...]:
        async with self._session_factory() as session, session.begin():
            rows = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT id, credential_id, public_key, sign_count, aaguid,
                                   backup_eligible, backup_state, user_verified, status,
                                   rp_id
                              FROM request_auth.read_webauthn_credentials(
                                  :native_identity_id
                              )
                            """
                        ),
                        {"native_identity_id": native_identity_id},
                    )
                )
                .mappings()
                .all()
            )
        return tuple(
            _record({**dict(row), "native_identity_id": native_identity_id}) for row in rows
        )

    async def finalize_registration(
        self,
        *,
        challenge_digest: bytes,
        credential_row_id: UUID,
        credential_id: bytes,
        public_key: bytes,
        sign_count: int,
        aaguid: str,
        backup_eligible: bool,
        backup_state: bool,
        user_verified: bool,
        rp_id: str | None = None,
        friendly_name: str | None = None,
    ) -> bool:
        async with self._session_factory() as session, session.begin():
            value = await session.scalar(
                text(
                    """
                    SELECT request_auth.finalize_webauthn_registration(
                        :challenge_digest, :credential_row_id, :credential_id,
                        :public_key, :sign_count, :aaguid, :backup_eligible,
                        :backup_state, :user_verified, :rp_id, :friendly_name
                    )
                    """
                ),
                {
                    "challenge_digest": challenge_digest,
                    "credential_row_id": credential_row_id,
                    "credential_id": credential_id,
                    "public_key": public_key,
                    "sign_count": sign_count,
                    "aaguid": aaguid,
                    "backup_eligible": backup_eligible,
                    "backup_state": backup_state,
                    "user_verified": user_verified,
                    "rp_id": rp_id,
                    "friendly_name": friendly_name,
                },
            )
        return value is True

    async def finalize_session_registration(
        self,
        *,
        session_id: UUID,
        cooldown_seconds: int,
        challenge_digest: bytes,
        credential_row_id: UUID,
        credential_id: bytes,
        public_key: bytes,
        sign_count: int,
        aaguid: str,
        backup_eligible: bool,
        backup_state: bool,
        user_verified: bool,
        rp_id: str | None = None,
        friendly_name: str | None = None,
    ) -> SessionPasskeyRegistration | None:
        async with self._session_factory() as session, session.begin():
            row = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT registered, action_proofs_from
                              FROM request_auth.register_session_webauthn_credential(
                                  :session_id, :cooldown_seconds, :challenge_digest,
                                  :credential_row_id, :credential_id, :public_key,
                                  :sign_count, :aaguid, :backup_eligible, :backup_state,
                                  :user_verified, :rp_id, :friendly_name
                              )
                            """
                        ),
                        {
                            "session_id": session_id,
                            "cooldown_seconds": cooldown_seconds,
                            "challenge_digest": challenge_digest,
                            "credential_row_id": credential_row_id,
                            "credential_id": credential_id,
                            "public_key": public_key,
                            "sign_count": sign_count,
                            "aaguid": aaguid,
                            "backup_eligible": backup_eligible,
                            "backup_state": backup_state,
                            "user_verified": user_verified,
                            "rp_id": rp_id,
                            "friendly_name": friendly_name,
                        },
                    )
                )
                .mappings()
                .one()
            )
        if row["registered"] is not True:
            return None
        waits_until = row["action_proofs_from"]
        return SessionPasskeyRegistration(
            action_proofs_from=(
                None if waits_until is None else _timestamp(waits_until, "passkey approvals start")
            )
        )

    async def finalize_authentication(
        self,
        *,
        challenge_digest: bytes,
        credential_row_id: UUID,
        native_identity_id: UUID,
        sign_count: int,
        backup_eligible: bool,
        backup_state: bool,
        user_verified: bool,
        session_id: UUID,
        token_digest: bytes,
        token_fingerprint: str,
        expires_at: datetime,
    ) -> bool:
        async with self._session_factory() as session, session.begin():
            value = await session.scalar(
                text(
                    """
                    SELECT request_auth.finalize_webauthn_authentication(
                        :challenge_digest, :credential_row_id, :native_identity_id,
                        :sign_count, :backup_eligible, :backup_state, :user_verified,
                        :session_id, :token_digest, :token_fingerprint, :expires_at
                    )
                    """
                ),
                {
                    "challenge_digest": challenge_digest,
                    "credential_row_id": credential_row_id,
                    "native_identity_id": native_identity_id,
                    "sign_count": sign_count,
                    "backup_eligible": backup_eligible,
                    "backup_state": backup_state,
                    "user_verified": user_verified,
                    "session_id": session_id,
                    "token_digest": token_digest,
                    "token_fingerprint": token_fingerprint,
                    "expires_at": expires_at,
                },
            )
        return value is True

    async def finalize_discoverable_authentication(
        self,
        *,
        challenge_digest: bytes,
        credential_row_id: UUID,
        sign_count: int,
        backup_eligible: bool,
        backup_state: bool,
        user_verified: bool,
        session_id: UUID,
        token_digest: bytes,
        token_fingerprint: str,
        expires_at: datetime,
        expected_authority_id: UUID,
        user_handle: bytes,
    ) -> UUID | None:
        async with self._session_factory() as session, session.begin():
            value = await session.scalar(
                text(
                    """
                    SELECT native_identity_id
                      FROM request_auth.finalize_discoverable_webauthn_authentication(
                          :challenge_digest, :credential_row_id, :sign_count,
                          :backup_eligible, :backup_state, :user_verified,
                          :session_id, :token_digest, :token_fingerprint, :expires_at,
                          :expected_authority_id, :user_handle
                      )
                    """
                ),
                {
                    "challenge_digest": challenge_digest,
                    "credential_row_id": credential_row_id,
                    "sign_count": sign_count,
                    "backup_eligible": backup_eligible,
                    "backup_state": backup_state,
                    "user_verified": user_verified,
                    "session_id": session_id,
                    "token_digest": token_digest,
                    "token_fingerprint": token_fingerprint,
                    "expires_at": expires_at,
                    "expected_authority_id": expected_authority_id,
                    "user_handle": user_handle,
                },
            )
        return None if value is None else UUID(str(value))

    async def finalize_step_up(
        self,
        *,
        challenge_digest: bytes,
        credential_row_id: UUID,
        session_id: UUID,
        native_identity_id: UUID,
        sign_count: int,
        backup_eligible: bool,
        user_verified: bool,
    ) -> bool:
        async with self._session_factory() as session, session.begin():
            value = await session.scalar(
                text(
                    """
                    SELECT request_auth.finalize_webauthn_step_up(
                        :challenge_digest, :credential_row_id, :session_id,
                        :native_identity_id, :sign_count, :backup_eligible,
                        :user_verified
                    )
                    """
                ),
                {
                    "challenge_digest": challenge_digest,
                    "credential_row_id": credential_row_id,
                    "session_id": session_id,
                    "native_identity_id": native_identity_id,
                    "sign_count": sign_count,
                    "backup_eligible": backup_eligible,
                    "user_verified": user_verified,
                },
            )
        return value is True

    async def finalize_setup_registration(
        self,
        *,
        challenge_digest: bytes,
        credential_row_id: UUID,
        credential_id: bytes,
        public_key: bytes,
        sign_count: int,
        aaguid: str,
        backup_eligible: bool,
        backup_state: bool,
        user_verified: bool,
        setup_session_id: UUID,
    ) -> bool:
        async with self._session_factory() as session, session.begin():
            value = await session.scalar(
                text(
                    """
                    SELECT request_auth.finalize_setup_webauthn_registration(
                        :challenge_digest, :credential_row_id, :credential_id,
                        :public_key, :sign_count, :aaguid, :backup_eligible,
                        :backup_state, :user_verified, :setup_session_id
                    )
                    """
                ),
                {
                    "challenge_digest": challenge_digest,
                    "credential_row_id": credential_row_id,
                    "credential_id": credential_id,
                    "public_key": public_key,
                    "sign_count": sign_count,
                    "aaguid": aaguid,
                    "backup_eligible": backup_eligible,
                    "backup_state": backup_state,
                    "user_verified": user_verified,
                    "setup_session_id": setup_session_id,
                },
            )
        return value is True

    async def revoke_credential(
        self,
        *,
        credential_row_id: UUID,
        native_identity_id: UUID,
        reason: str,
    ) -> bool:
        async with self._session_factory() as session, session.begin():
            revoked = await session.scalar(
                text(
                    """
                    SELECT request_auth.revoke_webauthn_credential(
                        :credential_row_id, :native_identity_id, :reason
                    )
                    """
                ),
                {
                    "credential_row_id": credential_row_id,
                    "native_identity_id": native_identity_id,
                    "reason": reason,
                },
            )
        return revoked is True

    async def read_own_credentials(self, *, session_id: UUID) -> tuple[OwnWebAuthnCredential, ...]:
        async with self._session_factory() as session, session.begin():
            rows = (
                (
                    await session.execute(
                        text(
                            "SELECT id, friendly_name, rp_id, created_at, last_used_at,"
                            " backup_eligible, backup_state, signed_in_with, revocable,"
                            " action_proofs_from"
                            " FROM request_auth.read_own_webauthn_credentials(:session_id)"
                        ),
                        {"session_id": session_id},
                    )
                )
                .mappings()
                .all()
            )
        return tuple(
            OwnWebAuthnCredential(
                id=UUID(str(row["id"])),
                friendly_name=None if row["friendly_name"] is None else str(row["friendly_name"]),
                rp_id=None if row["rp_id"] is None else str(row["rp_id"]),
                created_at=_timestamp(row["created_at"], "credential creation"),
                last_used_at=(
                    None
                    if row["last_used_at"] is None
                    else _timestamp(row["last_used_at"], "credential use")
                ),
                backup_eligible=bool(row["backup_eligible"]),
                backup_state=bool(row["backup_state"]),
                signed_in_with=bool(row["signed_in_with"]),
                revocable=bool(row["revocable"]),
                action_proofs_from=(
                    None
                    if row["action_proofs_from"] is None
                    else _timestamp(row["action_proofs_from"], "passkey approvals start")
                ),
            )
            for row in rows
        )

    async def rename_own_credential(
        self, *, session_id: UUID, credential_row_id: UUID, friendly_name: str
    ) -> str:
        async with self._session_factory() as session, session.begin():
            value = await session.scalar(
                text("SELECT request_auth.rename_own_webauthn_credential(:s, :c, :n)"),
                {"s": session_id, "c": credential_row_id, "n": friendly_name},
            )
        return str(value)

    async def revoke_own_credential(self, *, session_id: UUID, credential_row_id: UUID) -> str:
        async with self._session_factory() as session, session.begin():
            value = await session.scalar(
                text("SELECT request_auth.revoke_own_webauthn_credential(:s, :c)"),
                {"s": session_id, "c": credential_row_id},
            )
        return str(value)

    async def create_action_challenge(
        self,
        *,
        challenge_id: UUID,
        session_id: UUID,
        native_identity_id: UUID,
        organization_id: UUID | None,
        principal_id: UUID,
        action_kind: str,
        action_digest: bytes,
        challenge_digest: bytes,
        expires_at: datetime,
    ) -> bool:
        values: dict[str, object] = {
            "id": challenge_id,
            "session_id": session_id,
            "identity": native_identity_id,
            "principal_id": principal_id,
            "kind": action_kind,
            "action_digest": action_digest,
            "challenge_digest": challenge_digest,
            "expires_at": expires_at,
        }
        if organization_id is None:
            # ADR 0024: platform scope; PostgreSQL checks an active HUMAN Platform
            # Principal bound to this identity.
            statement = text(
                "SELECT request_auth.create_webauthn_platform_action_challenge("
                ":id,:session_id,:identity,:principal_id,"
                ":kind,:action_digest,:challenge_digest,:expires_at)"
            )
        else:
            values["organization_id"] = organization_id
            statement = text(
                "SELECT request_auth.create_webauthn_action_challenge("
                ":id,:session_id,:identity,:organization_id,:principal_id,"
                ":kind,:action_digest,:challenge_digest,:expires_at)"
            )
        async with self._session_factory() as session, session.begin():
            created = await session.scalar(statement, values)
        return created is True

    async def read_action_challenge(
        self, *, challenge_digest: bytes
    ) -> ActionChallengeScope | None:
        async with self._session_factory() as session, session.begin():
            row = (
                (
                    await session.execute(
                        text("SELECT * FROM request_auth.read_webauthn_action_challenge(:d)"),
                        {"d": challenge_digest},
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        return ActionChallengeScope(
            id=UUID(str(row["id"])),
            session_id=UUID(str(row["session_id"])),
            native_identity_id=UUID(str(row["native_identity_id"])),
            organization_id=None
            if row["organization_id"] is None
            else UUID(str(row["organization_id"])),
            principal_id=UUID(str(row["principal_id"])),
            action_kind=str(row["action_kind"]),
            action_digest=bytes(row["action_digest"]),
            expires_at=_timestamp(row["challenge_expires_at"], "action challenge expiry"),
        )

    async def finalize_action_proof(
        self,
        *,
        challenge_digest: bytes,
        credential_row_id: UUID,
        session_id: UUID,
        native_identity_id: UUID,
        sign_count: int,
        backup_eligible: bool,
        user_verified: bool,
        proof_digest: bytes,
        proof_expires_at: datetime,
    ) -> bool:
        async with self._session_factory() as session, session.begin():
            value = await session.scalar(
                text(
                    "SELECT request_auth.finalize_webauthn_action_proof("
                    ":challenge_digest,:credential_row_id,:session_id,:identity,"
                    ":sign_count,:backup_eligible,:user_verified,:proof_digest,:proof_expires_at)"
                ),
                {
                    "challenge_digest": challenge_digest,
                    "credential_row_id": credential_row_id,
                    "session_id": session_id,
                    "identity": native_identity_id,
                    "sign_count": sign_count,
                    "backup_eligible": backup_eligible,
                    "user_verified": user_verified,
                    "proof_digest": proof_digest,
                    "proof_expires_at": proof_expires_at,
                },
            )
        return value is True


def _record(row: Mapping[str, Any]) -> WebAuthnCredentialRecord:
    return WebAuthnCredentialRecord(
        id=UUID(str(row["id"])),
        native_identity_id=UUID(str(row["native_identity_id"])),
        credential_id=bytes(row["credential_id"]),  # type: ignore[arg-type]
        public_key=bytes(row["public_key"]),  # type: ignore[arg-type]
        sign_count=int(row["sign_count"]),  # type: ignore[arg-type]
        aaguid=str(row["aaguid"]),
        backup_eligible=bool(row["backup_eligible"]),
        backup_state=bool(row["backup_state"]),
        user_verified=bool(row["user_verified"]),
        status=str(row["status"]),
        user_handle=(None if row.get("user_handle") is None else bytes(row["user_handle"])),
        rp_id=None if row.get("rp_id") is None else str(row["rp_id"]),
    )


def _timestamp(value: object, label: str) -> datetime:
    if not isinstance(value, datetime):
        raise RuntimeError(f"WebAuthn {label} could not be materialized")
    return value


def _uuid_or_none(value: object) -> UUID | None:
    if value is None:
        return None
    return UUID(str(value))
