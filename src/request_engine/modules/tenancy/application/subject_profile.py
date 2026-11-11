"""T2: the patient's own platform profile, through the S0d ``subject_channel_consent`` proof.

Owner decision 2026-11-10 (Ley 172-13 art. 5.4/27/28): data passes between clinics only
with the patient's «sí», given from the patient's own WhatsApp number (attested by the
channel adapter in ``X-RE-Inbound-Contact``). Only identity and contact cross: the display
name the patient consented to; the number is the key; nothing clinical and never which
clinic. Every consent records the date, the exact text shown and the message id.

Silence: no response tells whether a profile exists beyond the two booleans the channel
adapter needs (``reuse_available``, ``save_available``); every reason a reuse cannot happen
is one indistinguishable ``SubjectProfileUnavailable``; revocation always answers the same.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from request_engine.modules.tenancy.contracts.party_registry import PartySourceKind
from request_engine.platform.security.inbound_contact import InboundContact

PROOF_KIND = "subject_channel_consent"
CONSENTED_FIELDS = ("display_name", "phone")
_MAX_TEXT = 2000
_MAX_MESSAGE_ID = 200


@dataclass(frozen=True, slots=True)
class SubjectConsent:
    """What the patient saw and answered: the exact text, the answering message, when."""

    text: str
    message_id: str | None
    consented_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SubjectProfileStatus:
    reuse_available: bool
    save_available: bool


@dataclass(frozen=True, slots=True)
class SubjectProfileQuery:
    organization_id: UUID
    principal_id: UUID
    sender: InboundContact


@dataclass(frozen=True, slots=True)
class SubjectProfileCommand:
    organization_id: UUID
    principal_id: UUID
    sender: InboundContact
    consent: SubjectConsent
    idempotency_key: str
    source_kind: PartySourceKind = PartySourceKind.OPERATOR
    platform: str | None = None
    technical_principal_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class SubjectProfileSaved:
    party_id: UUID


@dataclass(frozen=True, slots=True)
class SubjectProfileAdopted:
    party_id: UUID
    display_name: str
    consented_fields: tuple[str, ...] = CONSENTED_FIELDS


class SubjectProfileHandler(Protocol):
    async def status(self, query: SubjectProfileQuery) -> SubjectProfileStatus: ...

    async def save(self, command: SubjectProfileCommand) -> SubjectProfileSaved: ...

    async def adopt(self, command: SubjectProfileCommand) -> SubjectProfileAdopted: ...

    async def revoke(self, command: SubjectProfileCommand) -> None: ...


def validate_subject_command(command: SubjectProfileCommand) -> SubjectProfileCommand:
    """Fail closed before any lookup: a WhatsApp sender, a real consent text, a key."""

    if not command.idempotency_key:
        raise ValueError("idempotency_key is required")
    if command.sender.channel != "whatsapp":
        raise ValueError("subject_channel_consent requires a WhatsApp sender")
    text = command.consent.text.strip()
    if not 1 <= len(text) <= _MAX_TEXT:
        raise ValueError(f"consent_text must have 1..{_MAX_TEXT} characters")
    message_id = command.consent.message_id
    if message_id is not None and not 1 <= len(message_id.strip()) <= _MAX_MESSAGE_ID:
        raise ValueError(f"consent_message_id must have 1..{_MAX_MESSAGE_ID} characters")
    return SubjectProfileCommand(
        organization_id=command.organization_id,
        principal_id=command.principal_id,
        sender=command.sender,
        consent=SubjectConsent(
            text=text,
            message_id=message_id.strip() if message_id else None,
            consented_at=command.consent.consented_at,
        ),
        idempotency_key=command.idempotency_key,
        source_kind=command.source_kind,
        platform=command.platform,
        technical_principal_id=command.technical_principal_id,
    )
