"""Relying party derived from the ceremony origin (INV-WEBAUTHN-ORIGIN-RP-001, ADR 0024).

Real fido2 verification with a real-crypto software authenticator. Plausible defects
caught: options built for the default RP whatever the origin, a client-reported origin
outside the allowlist accepted, verification trusting the reported origin instead of the
signed one, an RP hash of another RP accepted, a malformed or non-suffix mapping
accepted from configuration, and the legacy two-setting configuration changing meaning.
"""

import copy
from uuid import uuid4

import pytest
from software_webauthn_authenticator import SoftwareAuthenticator

from request_engine.bootstrap.settings import PlatformControlSettings, webauthn_policy
from request_engine.platform.security.action_proof import ActionBinding
from request_engine.platform.security.webauthn import (
    WebAuthnOriginNotAllowed,
    WebAuthnPolicy,
    WebAuthnService,
    WebAuthnVerificationError,
    parse_origin_rp_ids,
)

LOCAL = "http://localhost:5173"
TUNNEL = "https://citas-test.quisqueyatech.com"
TUNNEL_RP = "citas-test.quisqueyatech.com"
POLICY = WebAuthnPolicy(
    rp_id="localhost",
    rp_name="Request Engine",
    allowed_origins=frozenset({"http://localhost:58202"}),
    origin_rp_ids=parse_origin_rp_ids(f"{LOCAL}=localhost,{TUNNEL}={TUNNEL_RP}"),
)


def _round_trip(
    service: WebAuthnService, authenticator: SoftwareAuthenticator, origin: str | None
) -> None:
    options = service.begin_registration(
        user_handle=authenticator.user_handle, user_name="owner", origin=origin
    )
    assert options.public_key["rp"]["id"] == authenticator.rp_id
    verified = service.verify_registration(
        credential=authenticator.registration_credential(
            challenge=options.challenge, user_handle=authenticator.user_handle
        ),
        expected_challenge=options.challenge,
    )
    login = service.begin_authentication(
        allow_credential_ids=[verified.credential_id], origin=origin
    )
    assert login.public_key["rpId"] == authenticator.rp_id
    service.verify_authentication(
        credential=authenticator.authentication_credential(challenge=login.challenge),
        expected_challenge=login.challenge,
        credential_id=verified.credential_id,
        public_key=verified.public_key,
        aaguid=verified.aaguid,
    )


@pytest.mark.parametrize(
    ("origin", "rp_id"),
    [(LOCAL, "localhost"), (TUNNEL, TUNNEL_RP), ("http://localhost:58202", "localhost")],
)
def test_each_allowlisted_origin_uses_its_own_relying_party(origin: str, rp_id: str) -> None:
    _round_trip(WebAuthnService(POLICY), SoftwareAuthenticator(rp_id=rp_id, origin=origin), origin)


def test_no_reported_origin_keeps_the_default_relying_party() -> None:
    service = WebAuthnService(POLICY)
    assert service.rp_id_for(None) == "localhost"
    _round_trip(service, SoftwareAuthenticator(rp_id="localhost", origin=LOCAL), None)


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example",
        "https://citas-test.quisqueyatech.com.evil",
        "https://CITAS-TEST.quisqueyatech.com",
        "http://citas-test.quisqueyatech.com",
        "https://citas-test.quisqueyatech.com/",
    ],
)
def test_unlisted_reported_origin_is_refused_at_begin(origin: str) -> None:
    service = WebAuthnService(POLICY)
    with pytest.raises(WebAuthnOriginNotAllowed):
        service.begin_authentication(origin=origin)
    with pytest.raises(WebAuthnOriginNotAllowed):
        service.begin_registration(user_handle=b"u" * 32, user_name="owner", origin=origin)


def test_verification_uses_the_signed_origin_never_the_reported_one() -> None:
    service = WebAuthnService(POLICY)
    tunnel = SoftwareAuthenticator(rp_id=TUNNEL_RP, origin=TUNNEL)
    options = service.begin_registration(
        user_handle=tunnel.user_handle, user_name="owner", origin=TUNNEL
    )
    verified = service.verify_registration(
        credential=tunnel.registration_credential(
            challenge=options.challenge, user_handle=tunnel.user_handle
        ),
        expected_challenge=options.challenge,
    )
    for signed_origin in ("https://evil.quisqueyatech.com", LOCAL):
        # Unlisted signed origin, or a listed one whose RP is not the authenticator's RP.
        forged = copy.copy(tunnel)
        forged.origin = signed_origin
        challenge = service.begin_authentication(origin=TUNNEL).challenge
        with pytest.raises(WebAuthnVerificationError):
            service.verify_authentication(
                credential=forged.authentication_credential(challenge=challenge),
                expected_challenge=challenge,
                credential_id=verified.credential_id,
                public_key=verified.public_key,
                aaguid=verified.aaguid,
            )


@pytest.mark.parametrize(
    "value",
    [
        "https://citas-test.quisqueyatech.com=quisqueyatech.org",
        "https://citas-test.quisqueyatech.com=other.citas-test.quisqueyatech.com",
        "http://citas-test.quisqueyatech.com=citas-test.quisqueyatech.com",
        "https://citas-test.quisqueyatech.com/app=citas-test.quisqueyatech.com",
        "https://citas-test.quisqueyatech.com",
        "=localhost",
        "http://localhost:5173=LOCALHOST",
    ],
)
def test_invalid_origin_mappings_are_rejected(value: str) -> None:
    with pytest.raises(ValueError):
        parse_origin_rp_ids(value)


def test_an_origin_cannot_map_to_two_relying_parties() -> None:
    with pytest.raises(ValueError, match="two relying parties"):
        WebAuthnPolicy(
            rp_id="localhost",
            rp_name="Request Engine",
            allowed_origins=frozenset(),
            origin_rp_ids=(
                (TUNNEL, TUNNEL_RP),
                (TUNNEL, "quisqueyatech.com"),
            ),
        )


def _settings(**overrides: str) -> PlatformControlSettings:
    values: dict[str, object] = {
        "database_url": "postgresql+psycopg://app:x@db:5432/re",
        "platform_read_database_url": "postgresql+psycopg://read:x@db:5432/re",
        "platform_control_database_url": "postgresql+psycopg://control:x@db:5432/re",
        "native_identity_authority_id": uuid4(),
        "webauthn_decoy_key": "d" * 32,
        **overrides,
    }
    return PlatformControlSettings.model_validate(values)


def test_settings_keep_the_legacy_pair_and_add_the_explicit_map() -> None:
    legacy = webauthn_policy(
        _settings(webauthn_rp_id="localhost", webauthn_allowed_origins="http://localhost:58202")
    )
    assert legacy.rp_id_for_origin("http://localhost:58202") == "localhost"
    assert legacy.rp_id_for_origin(TUNNEL) is None
    both = webauthn_policy(
        _settings(
            webauthn_allowed_origins="http://localhost:58202,http://localhost:8788",
            webauthn_origins=f"{LOCAL}=localhost,{TUNNEL}={TUNNEL_RP}",
        )
    )
    assert {
        origin: both.rp_id_for_origin(origin)
        for origin in ("http://localhost:58202", "http://localhost:8788", LOCAL, TUNNEL)
    } == {
        "http://localhost:58202": "localhost",
        "http://localhost:8788": "localhost",
        LOCAL: "localhost",
        TUNNEL: TUNNEL_RP,
    }
    with pytest.raises(ValueError):
        _settings(webauthn_origins=f"{TUNNEL}=example.com")


def test_action_binding_ties_scope_to_kind() -> None:
    principal = uuid4()
    ActionBinding(None, principal, "platform.account_invite", {})
    ActionBinding(uuid4(), principal, "staff.invite", {})
    with pytest.raises(ValueError):
        ActionBinding(uuid4(), principal, "platform.account_invite", {})
    with pytest.raises(ValueError):
        ActionBinding(None, principal, "staff.invite", {})
