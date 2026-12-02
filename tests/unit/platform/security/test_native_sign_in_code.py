"""Unit proofs of WhatsApp sign-in code helpers and their webhook mapping (ADR 0027).

Plausible defects caught: codes that are not six digits or reuse a fixed value; a digest
that ignores the key or the handle; non-phone handles admitted; a short key accepted; the
code session classified as anything but out-of-band, or out-of-band satisfying a step-up;
a channels refusal (2xx {"status": "failed"}) treated as delivered, or a transport failure
treated as definite.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from request_engine.bootstrap.native_auth_whatsapp_delivery_worker import (
    WebhookAuthWhatsAppMessenger,
)
from request_engine.modules.communications.contracts.delivery import (
    ProviderDeliveryResult,
    ProviderDeliveryStatus,
    ProviderLookupRequest,
    ProviderSendRequest,
)
from request_engine.platform.security.assurance import (
    AuthenticationAssurance,
    assurance_satisfies,
    classify_assurance,
    evidence_from_values,
)
from request_engine.platform.security.freshness import (
    ReauthenticationRequired,
    require_recent_authentication,
)
from request_engine.platform.security.native_auth_whatsapp_delivery import (
    AuthWhatsAppMessage,
    AuthWhatsAppSendStatus,
)
from request_engine.platform.security.native_sign_in_code import (
    SignInCodeKey,
    new_sign_in_code,
    phone_login_handle,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]


def test_codes_are_six_random_digits_and_digests_bind_key_and_handle() -> None:
    codes = {new_sign_in_code() for _ in range(200)}
    assert all(len(code) == 6 and code.isdigit() for code in codes)
    assert len(codes) > 150
    key = SignInCodeKey(b"k" * 32)
    other = SignInCodeKey(b"j" * 32)
    digest = key.digest(login_handle="18095550123", code="123456")
    assert len(digest) == 32
    assert digest != other.digest(login_handle="18095550123", code="123456")
    assert digest != key.digest(login_handle="18095550124", code="123456")
    assert digest != key.digest(login_handle="18095550123", code="123457")
    with pytest.raises(ValueError):
        SignInCodeKey(b"short")
    assert "k" * 32 not in repr(key)


def test_only_e164_digit_handles_receive_codes() -> None:
    assert phone_login_handle(" 18095550123 ") == "18095550123"
    assert phone_login_handle("+18095550123") is None
    assert phone_login_handle("1234567") is None
    assert phone_login_handle("1" * 16) is None
    assert phone_login_handle("ana@correo.example") is None


class _Actor:
    def __init__(self, assurance: AuthenticationAssurance) -> None:
        self.authentication_assurance = assurance
        self.user_verified = False
        self.recovery_derived = False
        self.recovery_restricted = False
        self.authenticated_at = datetime.now(UTC)


def test_a_code_session_is_out_of_band_and_never_a_recent_proof() -> None:
    evidence = evidence_from_values(["sign_in_code"])
    assert classify_assurance(evidence) is AuthenticationAssurance.OUT_OF_BAND
    stepped = evidence_from_values(["sign_in_code", "webauthn"], user_verified=True)
    assert classify_assurance(stepped) is AuthenticationAssurance.PHISHING_RESISTANT
    with_password = evidence_from_values(["sign_in_code", "password"])
    assert classify_assurance(with_password) is AuthenticationAssurance.SINGLE_FACTOR
    for required in (
        AuthenticationAssurance.SINGLE_FACTOR,
        AuthenticationAssurance.MFA,
        AuthenticationAssurance.PHISHING_RESISTANT,
    ):
        assert not assurance_satisfies(AuthenticationAssurance.OUT_OF_BAND, required)
    with pytest.raises(ReauthenticationRequired):
        require_recent_authentication(
            _Actor(AuthenticationAssurance.OUT_OF_BAND), now=datetime.now(UTC)
        )
    require_recent_authentication(
        _Actor(AuthenticationAssurance.SINGLE_FACTOR), now=datetime.now(UTC)
    )


class _Provider:
    def __init__(self, result: ProviderDeliveryResult | Exception) -> None:
        self.result = result
        self.requests: list[ProviderSendRequest] = []

    async def send(self, request: ProviderSendRequest) -> ProviderDeliveryResult:
        self.requests.append(request)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def lookup(self, request: ProviderLookupRequest) -> ProviderDeliveryResult:
        raise AssertionError("not used")


def _message() -> AuthWhatsAppMessage:
    return AuthWhatsAppMessage(
        delivery_id=uuid4(),
        purpose="auth.sign_in_code",
        destination="+18095550123",
        values={"code": "042137", "expires_minutes": 5},
        dedupe_key="auth.sign_in_code:x:1",
        attempt_no=1,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )


@pytest.mark.asyncio
async def test_the_webhook_mapping_separates_delivered_refused_and_retryable() -> None:
    accepted = _Provider(
        ProviderDeliveryResult(
            status=ProviderDeliveryStatus.ACCEPTED,
            provider_message_id="wamid.1",
            result_data={"remote_status": "accepted"},
        )
    )
    result = await WebhookAuthWhatsAppMessenger(accepted).send(_message())
    assert (result.status, result.provider_message_id) == (
        AuthWhatsAppSendStatus.ACCEPTED,
        "wamid.1",
    )
    sent = accepted.requests[0]
    assert (sent.scope, sent.organization_id, sent.contact_point_id) == ("platform", None, None)
    assert sent.render_context == {
        "code": "042137",
        "expires_minutes": 5,
        "purpose": "auth.sign_in_code",
        "scope": "platform",
    }

    refused = _Provider(
        ProviderDeliveryResult(
            status=ProviderDeliveryStatus.ACCEPTED,
            result_data={"remote_status": "failed", "remote_error_code": "no_number"},
        )
    )
    result = await WebhookAuthWhatsAppMessenger(refused).send(_message())
    assert (result.status, result.error_class) == (
        AuthWhatsAppSendStatus.FAILED,
        "channels_no_number",
    )

    unreachable = _Provider(
        ProviderDeliveryResult(
            status=ProviderDeliveryStatus.FAILED,
            retryable=True,
            result_data={"error_class": "outbound_fenced"},
        )
    )
    result = await WebhookAuthWhatsAppMessenger(unreachable).send(_message())
    assert (result.status, result.error_class) == (AuthWhatsAppSendStatus.RETRY, "outbound_fenced")
