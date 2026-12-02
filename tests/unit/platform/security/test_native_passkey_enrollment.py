"""Session-less passkey enrollment: admission budget and ceremony bounds (ADR 0026).

Plausible defects caught: a public enrollment route left outside the authentication
admission budget (unbounded attestation/DB work for anonymous callers); a ceremony
lifetime beyond what PostgreSQL accepts; a recovery ceremony opened without its proof.
"""

from datetime import timedelta
from typing import Any, cast
from uuid import uuid4

import pytest

from request_engine.modules.tenancy.api.passkey_enrollment import (
    ACCOUNT_PASSKEY_ENROLL_PATH,
    ACCOUNT_PASSKEY_OPTIONS_PATH,
    STAFF_PASSKEY_ENROLL_PATH,
    STAFF_PASSKEY_OPTIONS_PATH,
)
from request_engine.platform.http.request_budget import PUBLIC_CREDENTIAL_PATHS
from request_engine.platform.security.native_passkey_enrollment import (
    NativePasskeyEnrollmentService,
    PasskeyEnrollmentInvalid,
    PasskeyEnrollmentProofInvalid,
    PasskeyEnrollmentPurpose,
    parse_recovery_proof,
)
from request_engine.platform.security.webauthn import WebAuthnPolicy

pytestmark = [pytest.mark.unit, pytest.mark.security]
_POLICY = WebAuthnPolicy(
    rp_id="localhost", rp_name="Request Engine", allowed_origins=frozenset({"https://localhost"})
)


class _NoStore:
    """Every read misses: nothing may be accepted without a stored ceremony."""

    async def read(self, **_: Any) -> None:
        return None

    async def recovery_identity(self, **_: Any) -> None:
        return None


def test_public_passkey_enrollment_routes_share_the_authentication_budget() -> None:
    assert {
        ACCOUNT_PASSKEY_OPTIONS_PATH,
        ACCOUNT_PASSKEY_ENROLL_PATH,
        STAFF_PASSKEY_OPTIONS_PATH,
        STAFF_PASSKEY_ENROLL_PATH,
    } <= PUBLIC_CREDENTIAL_PATHS


@pytest.mark.parametrize("ttl", [timedelta(0), timedelta(minutes=10, seconds=1)])
def test_ceremony_lifetime_is_bounded(ttl: timedelta) -> None:
    with pytest.raises(ValueError):
        NativePasskeyEnrollmentService(
            policy=_POLICY, store=cast(Any, _NoStore()), ceremony_ttl=ttl
        )


@pytest.mark.asyncio
async def test_unknown_handles_and_proofs_are_refused_before_any_write() -> None:
    service = NativePasskeyEnrollmentService(policy=_POLICY, store=cast(Any, _NoStore()))
    for handle in ("not-a-handle", f"{uuid4()}.{'s' * 43}"):
        with pytest.raises(PasskeyEnrollmentInvalid):
            await service.verify(
                purpose=PasskeyEnrollmentPurpose.ACCOUNT_INVITATION,
                binding_digest=b"b" * 32,
                enrollment_handle=handle,
                credential={},
                friendly_name=None,
            )
    with pytest.raises(PasskeyEnrollmentProofInvalid):
        await service.begin_for_recovery(recovery_token=f"{uuid4()}.{'s' * 43}", origin=None)
    with pytest.raises(PasskeyEnrollmentProofInvalid):
        parse_recovery_proof("no-separator")
    with pytest.raises(ValueError):
        await service.begin_for_invitation(
            purpose=PasskeyEnrollmentPurpose.RECOVERY,
            binding_digest=b"b" * 32,
            reference_id=uuid4(),
            login_handle="+18095550101",
            origin=None,
        )
