"""Any device and any user verification; default passkey names (ADR 0025).

Plausible defects caught: registration options that pin ``platform`` authenticators
(excluding security keys and the QR/hybrid phone flow) or downgrade user verification;
a verified registration that does not report the RP its signed origin maps to; default
names that mislabel Edge/Samsung/Chrome on iOS as Chrome/Safari; names with control
characters or unbounded length accepted.
"""

import pytest
from software_webauthn_authenticator import SoftwareAuthenticator

from request_engine.platform.security.native_webauthn_credentials import (
    PasskeyNameInvalid,
    normalize_friendly_name,
    passkey_label_from_user_agent,
)
from request_engine.platform.security.webauthn import (
    WebAuthnPolicy,
    WebAuthnService,
    public_key_to_json,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

_POLICY = WebAuthnPolicy(
    rp_id="localhost",
    rp_name="Request Engine",
    allowed_origins=frozenset({"https://localhost"}),
    origin_rp_ids=(("https://citas.example.do", "citas.example.do"),),
)


def test_registration_accepts_every_authenticator_kind_with_required_user_verification() -> None:
    options = WebAuthnService(_POLICY).begin_registration(user_handle=b"u" * 32, user_name="ana")
    selection = public_key_to_json(dict(options.public_key))["authenticatorSelection"]
    assert selection == {
        "residentKey": "required",
        "requireResidentKey": True,
        "userVerification": "required",
    }


def test_verified_registration_reports_the_rp_of_the_signed_origin() -> None:
    service = WebAuthnService(_POLICY)
    for origin, rp_id in (
        ("https://localhost", "localhost"),
        ("https://citas.example.do", "citas.example.do"),
    ):
        device = SoftwareAuthenticator(rp_id=rp_id, origin=origin)
        options = service.begin_registration(
            user_handle=device.user_handle, user_name="ana", origin=origin
        )
        verified = service.verify_registration(
            credential=device.registration_credential(
                challenge=options.challenge, public_key=options.public_key
            ),
            expected_challenge=options.challenge,
        )
        assert verified.rp_id == rp_id


@pytest.mark.parametrize(
    ("user_agent", "label"),
    [
        (
            "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/130.0.0.0 Mobile Safari/537.36",
            "Android · Chrome",
        ),
        (
            "Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) "
            "SamsungBrowser/26.0 Chrome/122.0.0.0 Mobile Safari/537.36",
            "Android · Samsung Internet",
        ),
        (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1",
            "iPhone · Safari",
        ),
        (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) CriOS/130.0 Mobile/15E148 Safari/604.1",
            "iPhone · Chrome",
        ),
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0",
            "Windows · Edge",
        ),
        (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7; rv:132.0) Gecko/20100101 "
            "Firefox/132.0",
            "Mac · Firefox",
        ),
        ("node", None),
        (None, None),
    ],
)
def test_default_name_from_user_agent(user_agent: str | None, label: str | None) -> None:
    assert passkey_label_from_user_agent(user_agent) == label


def test_names_are_trimmed_bounded_and_printable() -> None:
    assert normalize_friendly_name("  Teléfono   de  Ana ") == "Teléfono de Ana"
    assert normalize_friendly_name("x" * 64) == "x" * 64
    for bad in ("", "   ", "x" * 65, "a\x00b", "a\u0085b"):
        with pytest.raises(PasskeyNameInvalid):
            normalize_friendly_name(bad)
