"""Action-bound passkey proof mechanics (ADR 0023).

Platform owns only the mechanics: the canonical digest of an action, the WebAuthn
challenge shape that embeds it, the opaque proof transport and its failures. What an
action *means* (its kind and canonical fields) belongs to the owning module, which
recomputes the binding from its own validated command before consuming a proof.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Final
from uuid import UUID

from request_engine.platform.security.native_auth import (
    SessionTokenInvalid,
    digest_opaque_secret,
    parse_opaque_token,
)

ACTION_PROOF_HEADER: Final = "X-RE-Action-Proof"
ACTION_PROOF_TTL: Final = timedelta(seconds=120)
ACTION_DIGEST_BYTES: Final = 32
_NONCE_BYTES: Final = 32
_KIND = re.compile(r"^[a-z][a-z_]*(\.[a-z][a-z_]*)+$")
_DIGEST_VERSION: Final = 1
# ADR 0024: a kind in this namespace approves a platform-plane action (no organization);
# every other kind approves an action inside one organization. Never both.
PLATFORM_ACTION_PREFIX: Final = "platform."

ActionValue = str | int | bool | None | list[str]


class ActionProofInvalid(PermissionError):
    """The presented proof is unknown, used, expired or belongs to another context."""


class ActionProofMismatch(PermissionError):
    """The proof is valid for this actor but approves a different action."""


@dataclass(frozen=True, slots=True)
class ActionBinding:
    """What a passkey approves: one action of one kind, by one principal, in one scope.

    Tenant scope carries the organization; platform scope (``platform.*`` kinds) carries
    none and its principal is a Platform Principal.
    """

    organization_id: UUID | None
    principal_id: UUID
    kind: str
    fields: Mapping[str, ActionValue]

    def __post_init__(self) -> None:
        if len(self.kind) > 100 or _KIND.fullmatch(self.kind) is None:
            raise ValueError("action kind is not canonical")
        if self.platform_scope != (self.organization_id is None):
            raise ValueError("platform.* kinds have no organization; other kinds need one")

    @property
    def platform_scope(self) -> bool:
        return self.kind.startswith(PLATFORM_ACTION_PREFIX)


@dataclass(frozen=True, slots=True)
class PresentedActionProof:
    proof_id: UUID
    digest: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class ActionProofReceipt:
    """Secret-free evidence recorded with the change the proof approved."""

    proof_id: UUID
    credential_hash: str


def action_digest(binding: ActionBinding) -> bytes:
    """SHA-256 of the canonical JSON of the binding (sorted keys, no whitespace)."""

    payload = {
        "v": _DIGEST_VERSION,
        "organization_id": None
        if binding.organization_id is None
        else str(binding.organization_id),
        "principal_id": str(binding.principal_id),
        "kind": binding.kind,
        "action": dict(binding.fields),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).digest()


def action_challenge(nonce: bytes, digest: bytes) -> bytes:
    """The WebAuthn challenge: a fresh nonce followed by the action digest it approves."""

    if len(nonce) != _NONCE_BYTES or len(digest) != ACTION_DIGEST_BYTES:
        raise ValueError("action challenge needs a 32-byte nonce and a 32-byte digest")
    return nonce + digest


def challenge_action_digest(challenge: bytes) -> bytes | None:
    """The action digest embedded in a signed challenge, or None when it has another shape."""

    if len(challenge) != _NONCE_BYTES + ACTION_DIGEST_BYTES:
        return None
    return challenge[_NONCE_BYTES:]


def parse_action_proof(raw: str | None) -> PresentedActionProof | None:
    """Parse the ``X-RE-Action-Proof`` header; absent means no proof was presented."""

    if raw is None:
        return None
    value = raw.strip()
    if not value or len(value) > 300:
        raise ActionProofInvalid("action proof is malformed")
    try:
        parsed = parse_opaque_token(value)
    except SessionTokenInvalid:
        raise ActionProofInvalid("action proof is malformed") from None
    return PresentedActionProof(
        proof_id=parsed.token_id, digest=digest_opaque_secret(parsed.secret)
    )


__all__ = [
    "ACTION_PROOF_HEADER",
    "ACTION_PROOF_TTL",
    "PLATFORM_ACTION_PREFIX",
    "ActionBinding",
    "ActionProofInvalid",
    "ActionProofMismatch",
    "ActionProofReceipt",
    "ActionValue",
    "PresentedActionProof",
    "action_challenge",
    "action_digest",
    "challenge_action_digest",
    "parse_action_proof",
]
