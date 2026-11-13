"""Request Engine-owned WebAuthn ceremony mechanics (ADR 0014 §5.5).

This module wraps a maintained WebAuthn library (Yubico ``fido2``) so that CBOR,
COSE, signature, origin, RP-ID and user-verification handling stay out of Request
Engine's business code. It exposes Request Engine value types and a sign-count
policy that avoids false lockouts for authenticators with zero or non-global
counters while still rejecting a genuine regression on a single-device credential.

The service is stateless: challenges are persisted by the caller (digest only),
and verification is reconstructed from the caller-supplied expected challenge.

Several browser origins may be served at once (ADR 0024): every allowed origin maps
to exactly one relying-party ID through an explicit deployment allowlist. Options are
built for the RP of the origin the caller reports (unknown origin -> rejected; no
origin -> the default RP, for callers that predate the mapping). Verification never
trusts that report: the RP is re-derived from the origin inside the signed client
data, which must be allowlisted, and the authenticator's RP-ID hash must match it.

Which authenticators are accepted (ADR 0025): ``userVerification`` is ``required``, which
WebAuthn satisfies with ANY user verification the authenticator performs — fingerprint,
face, or the device PIN/pattern/password. The relying party only sees the UV flag, never
the method, so nothing here (or anywhere in Request Engine) can or does demand biometrics.
No ``authenticatorAttachment`` is ever sent: platform authenticators (the phone or
computer itself) and cross-platform ones (security keys, a phone used through the QR /
hybrid flow) are all allowed. ``residentKey`` is ``required`` because sign-in is
usernameless (discoverable credentials); a security key must therefore support
discoverable credentials (every FIDO2 key does; U2F-only keys do not).
"""

from __future__ import annotations

import hashlib
import secrets
import struct
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, cast
from urllib.parse import urlsplit

from fido2 import cbor
from fido2.cose import CoseKey
from fido2.server import Fido2Server
from fido2.utils import websafe_encode
from fido2.webauthn import (
    AttestationConveyancePreference,
    AttestedCredentialData,
    AuthenticationResponse,
    AuthenticatorAttachment,
    AuthenticatorData,
    CredentialCreationOptions,
    CredentialRequestOptions,
    PublicKeyCredentialDescriptor,
    PublicKeyCredentialRpEntity,
    PublicKeyCredentialType,
    PublicKeyCredentialUserEntity,
    RegistrationResponse,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

_MAX_CHALLENGE_TTL_SECONDS = 900

CHALLENGE_BYTES = 32


class _CeremonyServer(Protocol):
    """The typed subset of the FIDO2 server surface Request Engine relies on.

    The library's ``extensions`` parameter is untyped, so binding a Protocol keeps
    strict type checking meaningful for every call Request Engine actually makes.
    """

    def register_begin(
        self,
        user: PublicKeyCredentialUserEntity,
        credentials: Sequence[PublicKeyCredentialDescriptor] | None = None,
        *,
        resident_key_requirement: ResidentKeyRequirement | None = None,
        user_verification: UserVerificationRequirement | None = None,
        authenticator_attachment: AuthenticatorAttachment | None = None,
        challenge: bytes | None = None,
    ) -> tuple[CredentialCreationOptions, object]: ...

    def register_complete(
        self,
        state: Mapping[str, object],
        response: Mapping[str, Any] | RegistrationResponse,
    ) -> AuthenticatorData: ...

    def authenticate_begin(
        self,
        credentials: Sequence[PublicKeyCredentialDescriptor] | None = None,
        *,
        user_verification: UserVerificationRequirement | None = None,
        challenge: bytes | None = None,
    ) -> tuple[CredentialRequestOptions, object]: ...

    def authenticate_complete(
        self,
        state: Mapping[str, object],
        credentials: Sequence[AttestedCredentialData],
        response: Mapping[str, Any] | AuthenticationResponse,
    ) -> AttestedCredentialData: ...


class WebAuthnError(Exception):
    """Base WebAuthn failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code


class WebAuthnVerificationError(WebAuthnError):
    pass


class WebAuthnInputError(WebAuthnError):
    pass


class WebAuthnOriginNotAllowed(WebAuthnInputError):
    """The reported ceremony origin is not in the deployment's origin allowlist."""


@dataclass(frozen=True, slots=True)
class WebAuthnPolicy:
    rp_id: str
    rp_name: str
    allowed_origins: frozenset[str]
    user_verification_required: bool = True
    challenge_ttl_seconds: int = 300
    attestation: str = "none"
    # Explicit origin -> RP ID allowlist (ADR 0024). ``allowed_origins`` keep using the
    # default ``rp_id``; an origin listed here uses its own RP ID instead.
    origin_rp_ids: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.rp_id.strip():
            raise ValueError("WebAuthn rp_id is required")
        if not self.allowed_origins and not self.origin_rp_ids:
            raise ValueError("WebAuthn allowed_origins cannot be empty")
        mapped: dict[str, str] = {}
        for origin, rp_id in self.origin_rp_ids:
            validate_origin_rp_id(origin, rp_id)
            if mapped.setdefault(origin, rp_id) != rp_id:
                raise ValueError(f"WebAuthn origin {origin} maps to two relying parties")
        if type(self.challenge_ttl_seconds) is not int:
            raise ValueError("WebAuthn challenge_ttl_seconds must be an exact integer")
        if not 0 < self.challenge_ttl_seconds <= _MAX_CHALLENGE_TTL_SECONDS:
            raise ValueError(
                f"WebAuthn challenge_ttl_seconds must be between 1 and {_MAX_CHALLENGE_TTL_SECONDS}"
            )
        if self.attestation not in {"none", "indirect", "direct", "enterprise"}:
            raise ValueError("Unsupported WebAuthn attestation preference")
        if self.attestation != "none":
            # No attestation verifier is wired yet; accepting a non-``none``
            # preference would silently trust an unverified attestation.
            raise ValueError("WebAuthn attestation must be 'none' until a verifier is configured")

    def rp_id_for_origin(self, origin: str) -> str | None:
        """The RP ID this deployment serves at ``origin``; None when it is not allowed."""

        for mapped_origin, rp_id in self.origin_rp_ids:
            if mapped_origin == origin:
                return rp_id
        return self.rp_id if origin in self.allowed_origins else None

    @property
    def relying_party_ids(self) -> frozenset[str]:
        return frozenset({self.rp_id, *(rp_id for _origin, rp_id in self.origin_rp_ids)})


def validate_origin_rp_id(origin: str, rp_id: str) -> None:
    """An explicit mapping must be a bare web origin whose host is the RP ID or below it."""

    parts = urlsplit(origin)
    host = parts.hostname
    if (
        parts.scheme not in {"https", "http"}
        or host is None
        or parts.path
        or parts.query
        or parts.fragment
        or parts.username is not None
        or origin != f"{parts.scheme}://{parts.netloc}"
        or origin != origin.lower()
    ):
        raise ValueError(f"WebAuthn origin is not a bare lowercase web origin: {origin!r}")
    if parts.scheme == "http" and host != "localhost" and not host.endswith(".localhost"):
        raise ValueError("WebAuthn http origins are allowed only for localhost")
    if not rp_id or rp_id != rp_id.lower() or ":" in rp_id or "/" in rp_id:
        raise ValueError(f"WebAuthn RP ID is invalid: {rp_id!r}")
    if host != rp_id and not host.endswith("." + rp_id):
        raise ValueError(f"WebAuthn RP ID {rp_id!r} is not a suffix of origin {origin!r}")


def parse_origin_rp_ids(value: str) -> tuple[tuple[str, str], ...]:
    """Parse ``"origin=rp_id,origin=rp_id"`` (deployment setting) and validate each pair."""

    pairs: list[tuple[str, str]] = []
    for item in value.split(","):
        entry = item.strip()
        if not entry:
            continue
        origin, separator, rp_id = entry.rpartition("=")
        if not separator or not origin.strip() or not rp_id.strip():
            raise ValueError(f"WebAuthn origin mapping must be origin=rp_id: {entry!r}")
        pair = (origin.strip(), rp_id.strip())
        validate_origin_rp_id(*pair)
        pairs.append(pair)
    return tuple(pairs)


@dataclass(frozen=True, slots=True)
class RegistrationOptions:
    challenge: bytes
    public_key: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class VerifiedRegistration:
    credential_id: bytes
    public_key: bytes
    sign_count: int
    aaguid: str
    backup_eligible: bool
    backup_state: bool
    user_verified: bool
    # The relying party the signed client origin maps to (ADR 0025): stored per credential
    # so later ceremonies offer only the credentials of their own RP.
    rp_id: str = ""


@dataclass(frozen=True, slots=True)
class AuthenticationOptions:
    challenge: bytes
    public_key: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class VerifiedAuthentication:
    credential_id: bytes
    sign_count: int
    user_verified: bool
    backup_eligible: bool
    backup_state: bool
    user_handle: bytes | None


def generate_challenge() -> bytes:
    return secrets.token_bytes(CHALLENGE_BYTES)


def challenge_digest(challenge: bytes) -> bytes:
    return hashlib.sha256(challenge).digest()


# fido2's bundled CBOR decoder leaves its input parameter untyped.
_decode_cbor: Callable[[bytes], object] = cast(
    "Callable[[bytes], object]",
    cbor.decode,  # pyright: ignore[reportUnknownMemberType]
)

# Failures raised by fido2/COSE/CBOR for client input or stored credential material.
# ``NotImplementedError`` covers an unsupported-but-parseable COSE algorithm and
# ``IndexError``/``OverflowError``/``RecursionError`` cover malformed/over-nested
# CBOR that the bundled decoder does not bound.
_VERIFICATION_ERRORS = (
    KeyError,
    TypeError,
    ValueError,
    AttributeError,
    UnicodeError,
    NotImplementedError,
    IndexError,
    OverflowError,
    RecursionError,
    struct.error,
)


def _jsonable(value: object) -> object:
    if isinstance(value, Mapping):
        mapping = cast("Mapping[object, object]", value)
        return {str(key): _jsonable(item) for key, item in mapping.items()}
    if isinstance(value, (list, tuple)):
        sequence = cast("Sequence[object]", value)
        return [_jsonable(item) for item in sequence]
    return value


def public_key_to_json(value: object) -> Any:
    """Recursively encode a WebAuthn public-key option tree for JSON transport.

    Raw ``bytes`` (challenge, credential ids) become websafe base64; mappings and
    sequences are preserved. The HTTP layer uses this for both setup and login so
    the wire shape stays identical across ceremonies.
    """

    if isinstance(value, Mapping):
        mapping = cast("Mapping[object, object]", value)
        return {str(key): public_key_to_json(item) for key, item in mapping.items()}
    if isinstance(value, (list, tuple)):
        sequence = cast("Sequence[object]", value)
        return [public_key_to_json(item) for item in sequence]
    if isinstance(value, (bytes, bytearray)):
        return websafe_encode(bytes(value))
    if isinstance(value, memoryview):
        return websafe_encode(value.tobytes())
    return value


def _user_verification(policy: WebAuthnPolicy) -> UserVerificationRequirement:
    if policy.user_verification_required:
        return UserVerificationRequirement.REQUIRED
    return UserVerificationRequirement.PREFERRED


# The fido2 ceremony state returned by ``register_begin``/``authenticate_begin``
# is an untyped, private data bag the library documents as "passed as is". Request
# Engine deliberately reconstructs exactly the two keys the library actually reads
# (verified against fido2 2.2.1) so raw challenges never reach durable storage.
# ``test_webauthn.py`` pins this contract against the installed library so a 2.x
# minor that changes the state shape fails loudly instead of silently weakening a
# check.
CEREMONY_STATE_KEYS = ("challenge", "user_verification")


def _ceremony_state(challenge: bytes, policy: WebAuthnPolicy) -> dict[str, object]:
    return {
        "challenge": websafe_encode(challenge),
        "user_verification": _user_verification(policy),
    }


def extract_registration_challenge(credential: Mapping[str, Any]) -> bytes:
    try:
        return RegistrationResponse.from_dict(credential).response.client_data.challenge
    except _VERIFICATION_ERRORS as exc:
        raise WebAuthnInputError(
            "webauthn_challenge_invalid", "Malformed registration credential"
        ) from exc


def extract_authentication_challenge(credential: Mapping[str, Any]) -> bytes:
    try:
        return AuthenticationResponse.from_dict(credential).response.client_data.challenge
    except _VERIFICATION_ERRORS as exc:
        raise WebAuthnInputError(
            "webauthn_challenge_invalid", "Malformed authentication credential"
        ) from exc


def extract_authentication_credential_id(credential: Mapping[str, Any]) -> bytes:
    try:
        return bytes(AuthenticationResponse.from_dict(credential).raw_id)
    except _VERIFICATION_ERRORS as exc:
        raise WebAuthnInputError(
            "webauthn_credential_invalid", "Malformed authentication credential"
        ) from exc


class WebAuthnService:
    """Provider-neutral WebAuthn registration/authentication verification."""

    def __init__(self, policy: WebAuthnPolicy) -> None:
        self._policy = policy
        self._servers: dict[str, _CeremonyServer] = {
            rp_id: self._ceremony_server(policy, rp_id) for rp_id in policy.relying_party_ids
        }

    @staticmethod
    def _ceremony_server(policy: WebAuthnPolicy, rp_id: str) -> _CeremonyServer:
        # One server per RP ID; it accepts only the origins the allowlist maps to it.
        return cast(
            _CeremonyServer,
            Fido2Server(
                PublicKeyCredentialRpEntity(name=policy.rp_name, id=rp_id),
                attestation=AttestationConveyancePreference(policy.attestation),
                verify_origin=lambda origin: policy.rp_id_for_origin(origin) == rp_id,
            ),
        )

    @property
    def policy(self) -> WebAuthnPolicy:
        return self._policy

    def rp_id_for(self, origin: str | None) -> str:
        """RP ID for the ceremony origin the caller reports (None -> default RP)."""

        if origin is None:
            return self._policy.rp_id
        rp_id = self._policy.rp_id_for_origin(origin)
        if rp_id is None:
            raise WebAuthnOriginNotAllowed(
                "webauthn_origin_not_allowed", "WebAuthn origin is not allowed"
            )
        return rp_id

    def _verifying_rp_id(self, client_origin: str) -> str:
        rp_id = self._policy.rp_id_for_origin(client_origin)
        if rp_id is None:
            raise WebAuthnVerificationError(
                "webauthn_origin_unknown", "The signed client origin is not allowed"
            )
        return rp_id

    def _verifying_server(self, client_origin: str) -> _CeremonyServer:
        return self._servers[self._verifying_rp_id(client_origin)]

    def begin_registration(
        self,
        *,
        user_handle: bytes,
        user_name: str,
        user_display_name: str | None = None,
        exclude_credential_ids: Sequence[bytes] = (),
        challenge: bytes | None = None,
        origin: str | None = None,
    ) -> RegistrationOptions:
        if len(user_handle) < 16:
            raise WebAuthnInputError(
                "webauthn_input_invalid", "WebAuthn user handle must be >= 16 bytes"
            )
        raw_challenge = challenge or generate_challenge()
        user = PublicKeyCredentialUserEntity(
            name=user_name, id=user_handle, display_name=user_display_name or user_name
        )
        exclude = [
            PublicKeyCredentialDescriptor(type=PublicKeyCredentialType.PUBLIC_KEY, id=credential_id)
            for credential_id in exclude_credential_ids
        ]
        options, _state = self._servers[self.rp_id_for(origin)].register_begin(
            user,
            credentials=exclude or None,
            resident_key_requirement=ResidentKeyRequirement.REQUIRED,
            user_verification=_user_verification(self._policy),
            # Deliberately unset: platform AND cross-platform authenticators (ADR 0025).
            authenticator_attachment=None,
            challenge=raw_challenge,
        )
        return RegistrationOptions(
            challenge=raw_challenge,
            public_key=cast(Mapping[str, Any], _jsonable(options.public_key)),
        )

    def verify_registration(
        self,
        *,
        credential: Mapping[str, Any],
        expected_challenge: bytes,
    ) -> VerifiedRegistration:
        state = _ceremony_state(expected_challenge, self._policy)
        try:
            client_origin = RegistrationResponse.from_dict(credential).response.client_data.origin
        except _VERIFICATION_ERRORS as exc:
            raise WebAuthnVerificationError(
                "webauthn_verification_failed", "Registration verification failed"
            ) from exc
        rp_id = self._verifying_rp_id(client_origin)
        try:
            auth_data = self._servers[rp_id].register_complete(state, credential)
        except _VERIFICATION_ERRORS as exc:
            raise WebAuthnVerificationError(
                "webauthn_verification_failed", "Registration verification failed"
            ) from exc
        credential_data = auth_data.credential_data
        if credential_data is None:
            raise WebAuthnVerificationError(
                "webauthn_verification_failed", "Registration lacks credential data"
            )
        if credential_data.public_key.ALGORITHM not in CoseKey.supported_algorithms():
            raise WebAuthnVerificationError(
                "webauthn_unsupported_algorithm",
                "Registration used an unsupported COSE algorithm",
            )
        return VerifiedRegistration(
            credential_id=bytes(credential_data.credential_id),
            public_key=cbor.encode(credential_data.public_key),
            sign_count=int(auth_data.counter),
            aaguid=bytes(credential_data.aaguid).hex(),
            backup_eligible=bool(auth_data.is_backup_eligible()),
            backup_state=bool(auth_data.is_backed_up()),
            user_verified=bool(auth_data.is_user_verified()),
            rp_id=rp_id,
        )

    def begin_authentication(
        self,
        *,
        allow_credential_ids: Sequence[bytes] = (),
        challenge: bytes | None = None,
        origin: str | None = None,
    ) -> AuthenticationOptions:
        raw_challenge = challenge or generate_challenge()
        allow = [
            PublicKeyCredentialDescriptor(type=PublicKeyCredentialType.PUBLIC_KEY, id=credential_id)
            for credential_id in allow_credential_ids
        ]
        options, _state = self._servers[self.rp_id_for(origin)].authenticate_begin(
            credentials=allow or None,
            user_verification=_user_verification(self._policy),
            challenge=raw_challenge,
        )
        return AuthenticationOptions(
            challenge=raw_challenge,
            public_key=cast(Mapping[str, Any], _jsonable(options.public_key)),
        )

    def verify_authentication(
        self,
        *,
        credential: Mapping[str, Any],
        expected_challenge: bytes,
        credential_id: bytes,
        public_key: bytes,
        aaguid: str,
    ) -> VerifiedAuthentication:
        state = _ceremony_state(expected_challenge, self._policy)
        try:
            client_origin = AuthenticationResponse.from_dict(credential).response.client_data.origin
        except _VERIFICATION_ERRORS as exc:
            raise WebAuthnVerificationError(
                "webauthn_verification_failed", "Authentication verification failed"
            ) from exc
        server = self._verifying_server(client_origin)
        try:
            stored = AttestedCredentialData.create(
                bytes.fromhex(aaguid),
                credential_id,
                CoseKey.parse(cast("Mapping[int, Any]", _decode_cbor(public_key))),
            )
            server.authenticate_complete(state, [stored], credential)
            authentication_response = AuthenticationResponse.from_dict(credential).response
            auth_data = authentication_response.authenticator_data
            user_handle = authentication_response.user_handle
        except _VERIFICATION_ERRORS as exc:
            raise WebAuthnVerificationError(
                "webauthn_verification_failed", "Authentication verification failed"
            ) from exc

        return VerifiedAuthentication(
            credential_id=credential_id,
            sign_count=int(auth_data.counter),
            user_verified=bool(auth_data.is_user_verified()),
            backup_eligible=bool(auth_data.is_backup_eligible()),
            backup_state=bool(auth_data.is_backed_up()),
            user_handle=None if user_handle is None else bytes(user_handle),
        )
