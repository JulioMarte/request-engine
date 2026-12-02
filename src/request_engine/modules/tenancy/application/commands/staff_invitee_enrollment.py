"""Passkey-first identity creation for the holder of a pending staff invitation (ADR 0026)."""

from typing import Protocol
from uuid import UUID

from request_engine.platform.security.native_passkey_enrollment import VerifiedPasskeyEnrollment


class StaffInviteeEnrollmentUnavailable(RuntimeError):
    """The login handle is taken (``login_taken``) or the native authority is unavailable."""

    def __init__(self, *, login_taken: bool) -> None:
        super().__init__("staff invitee enrollment is unavailable")
        self.login_taken = login_taken


class StaffInviteePasskeyEnrollment(Protocol):
    """Creates the invitee's identity with its first passkey and session, atomically.

    The invitation only admits the identity; acceptance stays ``staff_invitation_accept``.
    Raises ``PasskeyEnrollmentProofInvalid`` (invitation no longer pending),
    ``PasskeyEnrollmentInvalid`` (ceremony rejected or replayed) or
    ``StaffInviteeEnrollmentUnavailable``.
    """

    async def enroll_staff_invitee(self, verified: VerifiedPasskeyEnrollment) -> UUID: ...
