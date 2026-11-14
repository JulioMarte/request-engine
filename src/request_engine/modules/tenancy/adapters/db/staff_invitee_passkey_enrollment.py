"""Staff invitee passkey enrollment through ``request_auth`` (ADR 0026)."""

from uuid import UUID

from request_engine.modules.tenancy.application.commands.staff_invitee_enrollment import (
    StaffInviteeEnrollmentUnavailable,
)
from request_engine.platform.db.passkey_enrollment_store import (
    PasskeyEnrollmentAuthorityUnavailable,
    PasskeyEnrollmentLoginUnavailable,
    PostgresPasskeyEnrollmentStore,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.native_passkey_enrollment import VerifiedPasskeyEnrollment


class PostgresStaffInviteePasskeyEnrollment:
    def __init__(self, session_factory: SessionFactory, *, native_authority_id: UUID) -> None:
        self._store = PostgresPasskeyEnrollmentStore(session_factory)
        self._authority = native_authority_id

    async def enroll_staff_invitee(self, verified: VerifiedPasskeyEnrollment) -> UUID:
        try:
            return await self._store.enroll_staff_invitee(
                identity_authority_id=self._authority, verified=verified
            )
        except PasskeyEnrollmentLoginUnavailable:
            raise StaffInviteeEnrollmentUnavailable(login_taken=True) from None
        except PasskeyEnrollmentAuthorityUnavailable:
            raise StaffInviteeEnrollmentUnavailable(login_taken=False) from None
