from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest

from request_engine.platform.security.recovery_codes import (
    NativeRecoveryCodeService,
    NativeRecoveryReadiness,
    RecoveryCodeConsumed,
    RecoveryCodeSetSummary,
    RecoverySessionPasswordCredential,
    generate_recovery_codes,
    normalize_recovery_code,
    recovery_code_digest,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]


@dataclass
class CreatedSet:
    set_id: UUID
    code_digests: tuple[bytes, ...]
    native_identity_id: UUID | None
    setup_session_id: UUID | None


class FakeRecoveryCodeStore:
    def __init__(self, *, created: bool = True) -> None:
        self._created = created
        self.created: list[CreatedSet] = []
        self.consumed: list[bytes] = []
        self.promoted: list[tuple[UUID, UUID]] = []
        self.revoked: list[tuple[UUID, str]] = []
        self.password_credential: RecoverySessionPasswordCredential | None = None
        self.password_completion: tuple[UUID, UUID, int] | None = None
        self.password_completion_allowed = True

    async def read_recovery_session_password_credential(
        self, *, session_id: UUID
    ) -> RecoverySessionPasswordCredential | None:
        return self.password_credential

    async def complete_recovery_with_password(
        self,
        *,
        session_id: UUID,
        credential_id: UUID,
        expected_recovery_epoch: int,
        expected_verifier: str,
        cooldown_seconds: int,
    ) -> bool:
        assert self.password_credential is not None
        assert expected_verifier == self.password_credential.verifier
        self.password_completion = (session_id, credential_id, expected_recovery_epoch)
        return self.password_completion_allowed

    async def create_set(
        self,
        *,
        set_id: UUID,
        code_digests: Sequence[bytes],
        native_identity_id: UUID | None = None,
        setup_session_id: UUID | None = None,
    ) -> bool:
        self.created.append(
            CreatedSet(
                set_id=set_id,
                code_digests=tuple(code_digests),
                native_identity_id=native_identity_id,
                setup_session_id=setup_session_id,
            )
        )
        return self._created

    async def consume(self, *, code_digest: bytes) -> RecoveryCodeConsumed | None:
        self.consumed.append(code_digest)
        return RecoveryCodeConsumed(native_identity_id=uuid4(), set_id=uuid4(), code_id=uuid4())

    async def consume_and_rotate_password(
        self,
        *,
        code_digest: bytes,
        new_credential_id: UUID,
        new_verifier: str,
    ) -> UUID | None:
        del code_digest, new_credential_id, new_verifier
        return uuid4()

    async def promote(self, *, set_id: UUID, native_identity_id: UUID) -> bool:
        self.promoted.append((set_id, native_identity_id))
        return True

    async def revoke(self, *, set_id: UUID, reason: str) -> bool:
        self.revoked.append((set_id, reason))
        return True

    async def summary(self, *, native_identity_id: UUID) -> tuple[RecoveryCodeSetSummary, ...]:
        return ()

    async def readiness(self, *, native_identity_id: UUID) -> NativeRecoveryReadiness | None:
        return NativeRecoveryReadiness(
            recovery_state="normal",
            recovery_epoch=0,
            last_recovered_at=None,
            last_recovery_method=None,
            completed_at=None,
            active_code_set=False,
            remaining_codes=0,
            active_webauthn_credentials=0,
        )

    async def complete_recovery(self, *, native_identity_id: UUID, cooldown_seconds: int) -> bool:
        return True


def test_generated_codes_are_grouped_base32() -> None:
    codes = generate_recovery_codes(3)
    assert len(codes) == 3
    for code in codes:
        assert len(code) == 26 + 6  # 26 base32 chars in 4-char groups
        assert all(character.isalnum() or character == "-" for character in code)
    assert len(set(codes)) == 3


@pytest.mark.asyncio
async def test_explicit_password_recovery_completion_verifies_before_writing_posture() -> None:
    from request_engine.platform.security.native_auth import CredentialInvalid, hash_password

    store = FakeRecoveryCodeStore()
    password = "current recovered password proof"
    credential = RecoverySessionPasswordCredential(uuid4(), uuid4(), 7, hash_password(password))
    store.password_credential = credential
    service = NativeRecoveryCodeService(store=store)
    session_id = uuid4()
    with pytest.raises(CredentialInvalid):
        await service.complete_recovery_with_password(session_id=session_id, password="wrong")
    assert store.password_completion is None
    assert credential.verifier not in repr(credential)

    readiness = await service.complete_recovery_with_password(
        session_id=session_id, password=password
    )
    assert readiness.recovery_state == "normal"
    assert store.password_completion == (session_id, credential.credential_id, 7)


@pytest.mark.asyncio
async def test_password_completion_rejects_a_concurrently_invalidated_recovery_proof() -> None:
    from request_engine.platform.security.native_auth import CredentialInvalid, hash_password

    store = FakeRecoveryCodeStore()
    password = "current recovered password proof"
    store.password_credential = RecoverySessionPasswordCredential(
        uuid4(), uuid4(), 7, hash_password(password)
    )
    store.password_completion_allowed = False
    service = NativeRecoveryCodeService(store=store)
    with pytest.raises(CredentialInvalid):
        await service.complete_recovery_with_password(session_id=uuid4(), password=password)


def test_digest_is_stable_across_normalization() -> None:
    code = generate_recovery_codes(1)[0]
    variants = [code, code.lower(), code.replace("-", ""), f"  {code}  "]
    digests = {recovery_code_digest(variant) for variant in variants}
    assert len(digests) == 1
    assert len(digests.pop()) == 32
    assert normalize_recovery_code(code).isalnum()


@pytest.mark.asyncio
async def test_issue_returns_plaintext_once_and_persists_only_digests() -> None:
    store = FakeRecoveryCodeStore()
    service = NativeRecoveryCodeService(store=store, code_count=5)
    identity_id = uuid4()

    codes = await service.issue_for_identity(native_identity_id=identity_id)

    assert len(codes) == 5
    assert len(store.created) == 1
    recorded = store.created[0]
    assert recorded.native_identity_id == identity_id
    assert recorded.setup_session_id is None
    assert len(recorded.code_digests) == 5
    assert all(len(digest) == 32 for digest in recorded.code_digests)
    # No plaintext code can appear in the persisted digests.
    assert all(code.encode("ascii") not in recorded.code_digests for code in codes)


@pytest.mark.asyncio
async def test_consume_normalizes_before_lookup() -> None:
    store = FakeRecoveryCodeStore()
    service = NativeRecoveryCodeService(store=store)
    code = generate_recovery_codes(1)[0]

    consumed = await service.consume(code=code.lower().replace("-", " "))

    assert consumed is not None
    assert store.consumed == [recovery_code_digest(code)]


@pytest.mark.asyncio
async def test_consume_rejects_short_input_without_store_call() -> None:
    store = FakeRecoveryCodeStore()
    service = NativeRecoveryCodeService(store=store)

    assert await service.consume(code="abcd") is None
    assert store.consumed == []


def test_generate_rejects_invalid_count() -> None:
    with pytest.raises(ValueError):
        generate_recovery_codes(0)
    with pytest.raises(ValueError):
        generate_recovery_codes(51)


@pytest.mark.asyncio
async def test_recovery_readiness_is_identity_scoped() -> None:
    store = FakeRecoveryCodeStore()
    service = NativeRecoveryCodeService(store=store)
    readiness = await service.readiness(native_identity_id=uuid4())
    assert readiness.recovery_state == "normal"
    assert readiness.recovery_restricted is False
