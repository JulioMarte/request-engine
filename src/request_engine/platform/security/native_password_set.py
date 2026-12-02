"""Create the first password of a passkey-only identity from a recent passkey session (ADR 0028).

Passkey-first identities (ADR 0026) have no password and rotation needs the current one. The
password stays optional: only a session whose last proof is a recent, user-verified passkey
may add it, never a WhatsApp-code (``out_of_band``, ADR 0027), password or recovery session,
so whoever takes over the phone number cannot plant a persistent password. PostgreSQL
(``request_auth.set_native_password_from_session``) re-checks every condition under the
identity lock, writes the credential, a ``password_added`` fact and the
``auth.password_added`` WhatsApp notice in one transaction. The password itself never leaves
this process: only its Argon2id verifier crosses the store boundary.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from request_engine.platform.security.freshness import (
    RecentAuthenticationRequired,
    RecoveryCompletionRequired,
)
from request_engine.platform.security.native_auth import CredentialInvalid, hash_password
from request_engine.platform.security.native_login_email import normalize_login_email
from request_engine.platform.security.password_work import run_password_work


class PasswordAlreadySet(RuntimeError):
    """The identity already has an active password; change it with rotation instead."""


class NativePasswordSetOutcome(StrEnum):
    SET = "set"
    PASSWORD_ALREADY_SET = "password_already_set"
    RECOVERY_RESTRICTED = "recovery_restricted"
    NOT_RECENT_PASSKEY = "not_recent_passkey"
    SESSION_INVALID = "session_invalid"


class NativePasswordSetStore(Protocol):
    async def set_password_from_session(
        self,
        *,
        session_id: UUID,
        credential_id: UUID,
        verifier: str,
        login_email: str | None = None,
        native_identity_id: UUID | None = None,
    ) -> NativePasswordSetOutcome: ...


class NativePasswordSetService:
    def __init__(self, *, store: NativePasswordSetStore) -> None:
        self._store = store

    async def set_password(
        self,
        *,
        session_id: UUID,
        new_password: str,
        login_email: str | None = None,
        native_identity_id: UUID | None = None,
    ) -> UUID:
        """Return the new credential id; the caller has already checked the session evidence.

        Raises ``PasswordPolicyViolation`` (hashing validates the policy before any write),
        ``PasswordAlreadySet``, ``RecoveryCompletionRequired``, ``RecentAuthenticationRequired``
        or ``CredentialInvalid`` (the PostgreSQL backstop's verdicts). With ``login_email``
        (ADR 0029, set in the same transaction as the password): ``LoginEmailInvalid`` before
        any hashing, ``LoginEmailUnavailable`` or ``LoginEmailNotAllowed`` with nothing written.
        """

        alias = None if login_email is None else normalize_login_email(login_email)
        verifier = await run_password_work(hash_password, new_password)
        credential_id = uuid4()
        outcome = await self._store.set_password_from_session(
            session_id=session_id,
            credential_id=credential_id,
            verifier=verifier,
            login_email=alias,
            native_identity_id=native_identity_id,
        )
        if outcome is NativePasswordSetOutcome.SET:
            return credential_id
        if outcome is NativePasswordSetOutcome.PASSWORD_ALREADY_SET:
            raise PasswordAlreadySet("the identity already has a password")
        if outcome is NativePasswordSetOutcome.RECOVERY_RESTRICTED:
            raise RecoveryCompletionRequired("complete account recovery before adding a password")
        if outcome is NativePasswordSetOutcome.NOT_RECENT_PASSKEY:
            raise RecentAuthenticationRequired("a recent passkey confirmation is required")
        raise CredentialInvalid("native session is not usable")


__all__ = [
    "NativePasswordSetOutcome",
    "NativePasswordSetService",
    "NativePasswordSetStore",
    "PasswordAlreadySet",
]
