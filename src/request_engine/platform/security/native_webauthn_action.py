"""Action-bound passkey ceremony for the current native session (ADR 0023).

begin    -> challenge = nonce || action_digest; only its SHA-256 is stored, bound to
            session, identity, organization (none for platform scope, ADR 0024),
            principal, kind and digest (TTL <= 120 s); options are built for the
            relying party of the reported browser origin (allowlisted)
complete -> verify the assertion in Python outside every lock (RP/origin, credential of
            the session identity, user verification REQUIRED), re-check the digest the
            authenticator actually signed, then one ``request_auth`` transaction consumes
            the ceremony, refreshes the session like a step-up and stores only the digest
            of an opaque single-use proof (TTL <= 120 s).
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID, uuid4

from request_engine.platform.security.action_proof import (
    ACTION_PROOF_TTL,
    ActionBinding,
    action_challenge,
    action_digest,
    challenge_action_digest,
)
from request_engine.platform.security.native_auth import issue_opaque_token
from request_engine.platform.security.native_webauthn_auth import (
    WebAuthnCeremonyError,
    WebAuthnCredentialRecord,
    active_credential_ids_for_rp,
)
from request_engine.platform.security.webauthn import (
    WebAuthnPolicy,
    WebAuthnService,
    WebAuthnVerificationError,
    challenge_digest,
    extract_authentication_challenge,
    extract_authentication_credential_id,
)


@dataclass(frozen=True, slots=True)
class ActionChallengeScope:
    id: UUID
    session_id: UUID
    native_identity_id: UUID
    organization_id: UUID | None
    principal_id: UUID
    action_kind: str
    action_digest: bytes
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ActionCeremonyStarted:
    public_key: Mapping[str, Any]
    action_digest: bytes
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ActionProofIssued:
    proof_id: UUID
    raw_proof: str = field(repr=False)
    expires_at: datetime
    organization_id: UUID | None
    action_kind: str
    action_digest: bytes


class WebAuthnActionProofStore(Protocol):
    async def read_credential(self, *, credential_id: bytes) -> WebAuthnCredentialRecord | None: ...

    async def read_credentials(
        self, *, native_identity_id: UUID
    ) -> tuple[WebAuthnCredentialRecord, ...]: ...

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
    ) -> bool: ...

    async def read_action_challenge(
        self, *, challenge_digest: bytes
    ) -> ActionChallengeScope | None: ...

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
    ) -> bool: ...


class NativeWebAuthnActionProofService:
    def __init__(
        self,
        *,
        policy: WebAuthnPolicy,
        store: WebAuthnActionProofStore,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        # An action approval always demands user verification, whatever the login policy.
        self._webauthn = WebAuthnService(replace(policy, user_verification_required=True))
        self._default_rp_id = policy.rp_id
        self._challenge_ttl = min(ACTION_PROOF_TTL, timedelta(seconds=policy.challenge_ttl_seconds))
        self._store = store
        self._clock = clock or (lambda: datetime.now(UTC))

    async def begin(
        self,
        *,
        session_id: UUID,
        native_identity_id: UUID,
        binding: ActionBinding,
        origin: str | None = None,
    ) -> ActionCeremonyStarted:
        # Only the credentials of the ceremony's relying party (ADR 0025): a passkey made
        # on another browser origin cannot answer here.
        credentials = active_credential_ids_for_rp(
            await self._store.read_credentials(native_identity_id=native_identity_id),
            rp_id=self._webauthn.rp_id_for(origin),
            default_rp_id=self._default_rp_id,
        )
        if not credentials:
            raise WebAuthnCeremonyError("webauthn_credential_unknown")
        digest = action_digest(binding)
        challenge = action_challenge(secrets.token_bytes(32), digest)
        options = self._webauthn.begin_authentication(
            allow_credential_ids=credentials, challenge=challenge, origin=origin
        )
        expires_at = self._clock() + self._challenge_ttl
        created = await self._store.create_action_challenge(
            challenge_id=uuid4(),
            session_id=session_id,
            native_identity_id=native_identity_id,
            organization_id=binding.organization_id,
            principal_id=binding.principal_id,
            action_kind=binding.kind,
            action_digest=digest,
            challenge_digest=challenge_digest(challenge),
            expires_at=expires_at,
        )
        if not created:
            raise WebAuthnCeremonyError("webauthn_challenge_not_created")
        return ActionCeremonyStarted(
            public_key=options.public_key, action_digest=digest, expires_at=expires_at
        )

    async def complete(
        self,
        *,
        session_id: UUID,
        native_identity_id: UUID,
        credential: Mapping[str, Any],
        platform_scope: bool = False,
    ) -> ActionProofIssued:
        """Complete a ceremony of the expected scope (tenant route vs platform route)."""

        challenge = extract_authentication_challenge(credential)
        digest = challenge_digest(challenge)
        scope = await self._store.read_action_challenge(challenge_digest=digest)
        if (
            scope is None
            or (scope.organization_id is None) != platform_scope
            or scope.session_id != session_id
            or scope.native_identity_id != native_identity_id
            or challenge_action_digest(challenge) != scope.action_digest
        ):
            raise WebAuthnCeremonyError("webauthn_challenge_unknown")
        record = await self._store.read_credential(
            credential_id=extract_authentication_credential_id(credential)
        )
        if (
            record is None
            or record.native_identity_id != native_identity_id
            or record.status != "active"
        ):
            raise WebAuthnCeremonyError("webauthn_credential_unknown")
        try:
            verified = self._webauthn.verify_authentication(
                credential=credential,
                expected_challenge=challenge,
                credential_id=record.credential_id,
                public_key=record.public_key,
                aaguid=record.aaguid,
            )
        except WebAuthnVerificationError:
            raise WebAuthnCeremonyError("webauthn_action_proof_rejected") from None
        if not verified.user_verified:
            raise WebAuthnCeremonyError("webauthn_action_proof_rejected")
        if verified.user_handle is not None and (
            record.user_handle is None or verified.user_handle != record.user_handle
        ):
            raise WebAuthnCeremonyError("webauthn_user_handle_mismatch")
        token = issue_opaque_token(token_id=scope.id)
        expires_at = self._clock() + ACTION_PROOF_TTL
        finalized = await self._store.finalize_action_proof(
            challenge_digest=digest,
            credential_row_id=record.id,
            session_id=session_id,
            native_identity_id=native_identity_id,
            sign_count=verified.sign_count,
            backup_eligible=verified.backup_eligible,
            user_verified=verified.user_verified,
            proof_digest=token.digest,
            proof_expires_at=expires_at,
        )
        if not finalized:
            raise WebAuthnCeremonyError("webauthn_action_proof_rejected")
        return ActionProofIssued(
            proof_id=scope.id,
            raw_proof=token.raw_token,
            expires_at=expires_at,
            organization_id=scope.organization_id,
            action_kind=scope.action_kind,
            action_digest=scope.action_digest,
        )


__all__ = [
    "ActionCeremonyStarted",
    "ActionChallengeScope",
    "ActionProofIssued",
    "NativeWebAuthnActionProofService",
    "WebAuthnActionProofStore",
]
