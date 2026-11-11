"""T3: one-time secure link for cédula and insurance before the appointment.

Decision 2026-11-10 (§7.2): WhatsApp Business policy forbids collecting full ID numbers in
chat, so the assistant sends a single-use, expiring link to a platform form; the values are
saved on the clinic's Party (identity document, insurance identifier) and never pass
through the assistant. Issuing the link is what authorizes exactly one later write of the
requested fields on that Party by whoever holds the token before it expires; the submission
is attributed to the subject (``source_kind = subject``) and audited under the issuer.

The form never reveals the patient's data or whether a value already exists in the
business: a value that conflicts with another record is not written and the link records
``needs_review`` for staff (no value is ever stored on the link).
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from request_engine.modules.tenancy.domain.party_intake import (
    DEFAULT_EXPIRY_MINUTES,
    MAX_EXPIRY_MINUTES,
    MIN_EXPIRY_MINUTES,
    IntakeInsurance,
    IntakeToken,
    IntakeValueInvalid,
    normalize_intake_cedula,
    normalize_intake_fields,
    normalize_intake_insurance,
)
from request_engine.platform.security.inbound_contact import InboundContact


class IntakeLinkInvalid(Exception):
    """Unknown, expired, used, superseded or locked link: one outcome for every reason."""


@dataclass(frozen=True, slots=True)
class IssueIntakeLinkCommand:
    organization_id: UUID
    principal_id: UUID
    sender: InboundContact
    fields: tuple[str, ...]
    idempotency_key: str
    expires_in_minutes: int = DEFAULT_EXPIRY_MINUTES
    reservation_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class IssuedIntakeLink:
    intake_link_id: UUID
    expires_at: datetime
    fields: tuple[str, ...]
    # The raw token exists only in the first response (only its hash is stored); a replay
    # of the same Idempotency-Key answers None and the caller issues a new link.
    token: str | None


@dataclass(frozen=True, slots=True)
class IntakeForm:
    business_display_name: str
    fields: tuple[str, ...]
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class IntakeSubmission:
    token: IntakeToken
    cedula: str | None
    insurance: IntakeInsurance | None
    without_insurance: bool


@dataclass(frozen=True, slots=True)
class IntakeLinkStatus:
    intake_link_id: UUID
    fields: tuple[str, ...]
    status: str
    expires_at: datetime
    created_at: datetime
    submitted_at: datetime | None
    outcome: str | None
    submitted_fields: tuple[str, ...]
    review_reasons: tuple[str, ...]


class PartyIntakeHandler(Protocol):
    async def issue(self, command: IssueIntakeLinkCommand) -> IssuedIntakeLink: ...

    async def read(self, token: IntakeToken) -> IntakeForm: ...

    async def count_rejected(self, token: IntakeToken) -> None: ...

    async def submit(self, submission: IntakeSubmission) -> None: ...

    async def list_for_party(
        self, organization_id: UUID, party_id: UUID
    ) -> tuple[IntakeLinkStatus, ...]: ...


def validate_issue(command: IssueIntakeLinkCommand) -> IssueIntakeLinkCommand:
    if not command.idempotency_key:
        raise ValueError("idempotency_key is required")
    if not MIN_EXPIRY_MINUTES <= command.expires_in_minutes <= MAX_EXPIRY_MINUTES:
        raise ValueError(
            f"expires_in_minutes must be between {MIN_EXPIRY_MINUTES} and {MAX_EXPIRY_MINUTES}"
        )
    return IssueIntakeLinkCommand(
        organization_id=command.organization_id,
        principal_id=command.principal_id,
        sender=command.sender,
        fields=normalize_intake_fields(command.fields),
        idempotency_key=command.idempotency_key,
        expires_in_minutes=command.expires_in_minutes,
        reservation_id=command.reservation_id,
    )


async def submit_intake(
    handler: PartyIntakeHandler,
    token: IntakeToken,
    *,
    cedula: str | None,
    insurance_issuer: str | None,
    insurance_member_id: str | None,
    without_insurance: bool,
) -> None:
    """Validate first; a malformed value counts against the link (10 locks it)."""

    try:
        normalized_cedula = normalize_intake_cedula(cedula) if cedula else None
        insurance = None
        if without_insurance and (insurance_issuer or insurance_member_id):
            raise IntakeValueInvalid("insurance", "either the insurance or none")
        if insurance_issuer or insurance_member_id:
            insurance = normalize_intake_insurance(
                insurance_issuer or "", insurance_member_id or ""
            )
        if normalized_cedula is None and insurance is None and not without_insurance:
            raise IntakeValueInvalid("form", "nothing was submitted")
    except IntakeValueInvalid:
        await handler.count_rejected(token)
        raise
    await handler.submit(
        IntakeSubmission(
            token=token,
            cedula=normalized_cedula,
            insurance=insurance,
            without_insurance=without_insurance,
        )
    )
