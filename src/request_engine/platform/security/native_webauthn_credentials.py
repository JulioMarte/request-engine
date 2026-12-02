"""A person's own passkeys: list, rename and revoke them (ADR 0025).

Every operation is selected only by the bearer session; there is no identity, principal or
organization argument, so a caller can never reach another person's credentials. Rename
and revoke are security changes: they require a credential proof of at most five minutes
(any proof: password or passkey; never recovery-derived), checked here first and again by
PostgreSQL in the same transaction that writes. PostgreSQL also refuses to revoke the last
active passkey of an identity that has no active password (lock-out guard), serialized on
the identity row, and records an append-only fact for each change.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

FRIENDLY_NAME_MAX = 64
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SPACES = re.compile(r"\s+")


class PasskeyNameInvalid(ValueError):
    """The requested passkey name is empty, too long or carries control characters."""


class PasskeyNotFound(LookupError):
    """No active passkey with that id belongs to the session's identity."""


class LastPasskeyRequired(PermissionError):
    """Revoking it would leave an account without a password and without a passkey."""


class PasskeySessionInvalid(PermissionError):
    """The session is no longer usable (revoked, expired, identity or authority disabled)."""


class PasskeyReauthenticationRequired(PermissionError):
    """The session's last credential proof is older than five minutes (or recovery-derived)."""


@dataclass(frozen=True, slots=True)
class OwnWebAuthnCredential:
    id: UUID
    friendly_name: str | None
    rp_id: str | None
    created_at: datetime
    last_used_at: datetime | None
    backup_eligible: bool
    backup_state: bool
    signed_in_with: bool
    revocable: bool
    # ADR 0027: added from a code-only session; it cannot approve actions before this.
    action_proofs_from: datetime | None = None


@dataclass(frozen=True, slots=True)
class PasskeyRevoked:
    # True when the acting session had signed in with that passkey and was ended with it.
    current_session_revoked: bool


class OwnWebAuthnCredentialStore(Protocol):
    async def read_own_credentials(
        self, *, session_id: UUID
    ) -> tuple[OwnWebAuthnCredential, ...]: ...

    async def rename_own_credential(
        self, *, session_id: UUID, credential_row_id: UUID, friendly_name: str
    ) -> str: ...

    async def revoke_own_credential(self, *, session_id: UUID, credential_row_id: UUID) -> str: ...


def normalize_friendly_name(value: str) -> str:
    """Collapse whitespace; refuse empty, over-long or control-character names."""

    if _CONTROL.search(value):
        raise PasskeyNameInvalid("passkey name has control characters")
    name = _SPACES.sub(" ", value).strip()
    if not 1 <= len(name) <= FRIENDLY_NAME_MAX:
        raise PasskeyNameInvalid("passkey name must have 1 to 64 characters")
    return name


_PLATFORMS = (
    ("Android", "Android"),
    ("iPhone", "iPhone"),
    ("iPad", "iPad"),
    ("CrOS", "ChromeOS"),
    ("Windows", "Windows"),
    ("Macintosh", "Mac"),
    ("Mac OS X", "Mac"),
    ("Linux", "Linux"),
)
# Order matters: Edge/Opera/Samsung announce "Chrome" too, Chrome announces "Safari".
_BROWSERS = (
    ("SamsungBrowser/", "Samsung Internet"),
    ("EdgA/", "Edge"),
    ("EdgiOS/", "Edge"),
    ("Edg/", "Edge"),
    ("OPR/", "Opera"),
    ("FxiOS/", "Firefox"),
    ("Firefox/", "Firefox"),
    ("CriOS/", "Chrome"),
    ("Chrome/", "Chrome"),
    ("Safari/", "Safari"),
)


def passkey_label_from_user_agent(user_agent: str | None) -> str | None:
    """A default, editable name such as ``Android · Chrome``; None when unrecognizable."""

    if not user_agent:
        return None
    platform = next((label for marker, label in _PLATFORMS if marker in user_agent), None)
    browser = next((label for marker, label in _BROWSERS if marker in user_agent), None)
    if platform is None and browser is None:
        return None
    return " · ".join(part for part in (platform, browser) if part is not None)


class NativeWebAuthnCredentialService:
    """Self-service passkey management for the session's own native identity."""

    def __init__(self, *, store: OwnWebAuthnCredentialStore, default_rp_id: str) -> None:
        self._store = store
        self._default_rp_id = default_rp_id

    @property
    def default_rp_id(self) -> str:
        """The RP a credential registered before RP tracking belongs to."""

        return self._default_rp_id

    async def list_own(self, *, session_id: UUID) -> tuple[OwnWebAuthnCredential, ...]:
        return await self._store.read_own_credentials(session_id=session_id)

    async def rename(self, *, session_id: UUID, credential_row_id: UUID, name: str) -> None:
        outcome = await self._store.rename_own_credential(
            session_id=session_id,
            credential_row_id=credential_row_id,
            friendly_name=normalize_friendly_name(name),
        )
        if outcome != "renamed":
            _raise_for(outcome)

    async def revoke(self, *, session_id: UUID, credential_row_id: UUID) -> PasskeyRevoked:
        outcome = await self._store.revoke_own_credential(
            session_id=session_id, credential_row_id=credential_row_id
        )
        if outcome == "revoked":
            return PasskeyRevoked(current_session_revoked=False)
        if outcome == "revoked_signed_out":
            return PasskeyRevoked(current_session_revoked=True)
        _raise_for(outcome)
        raise AssertionError("unreachable")


def _raise_for(outcome: str) -> None:
    if outcome == "not_found":
        raise PasskeyNotFound("passkey not found")
    if outcome == "last_credential":
        raise LastPasskeyRequired("the last passkey of an account without password")
    if outcome == "reauthentication_required":
        raise PasskeyReauthenticationRequired("recent authentication is required")
    if outcome == "invalid_name":
        raise PasskeyNameInvalid("passkey name is invalid")
    raise PasskeySessionInvalid("session is not usable")


__all__ = [
    "FRIENDLY_NAME_MAX",
    "LastPasskeyRequired",
    "NativeWebAuthnCredentialService",
    "OwnWebAuthnCredential",
    "OwnWebAuthnCredentialStore",
    "PasskeyNameInvalid",
    "PasskeyNotFound",
    "PasskeyReauthenticationRequired",
    "PasskeyRevoked",
    "PasskeySessionInvalid",
    "normalize_friendly_name",
    "passkey_label_from_user_agent",
]
