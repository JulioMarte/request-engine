"""A person's notification preferences: holder (by chat) and staff operations (N2)."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from request_engine.modules.communications.domain.preferences import validate_choice
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.inbound_contact import InboundContact


@dataclass(frozen=True, slots=True)
class PreferenceChoice:
    category: str
    channel: str
    opted_in: bool
    consent_source: str
    evidence: str | None
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class PreferenceRecord:
    category: str
    channel: str
    opted_in: bool
    consent_source: str
    consent_at: datetime
    evidence: str | None
    revision: int


@dataclass(frozen=True, slots=True)
class CategoryState:
    category: str
    receives: bool
    choices: tuple[PreferenceRecord, ...]


@dataclass(frozen=True, slots=True)
class PartyPreferences:
    party_id: UUID
    categories: tuple[CategoryState, ...]


class PreferenceHandler(Protocol):
    async def list_mine(
        self, actor: ActorContext, sender: InboundContact
    ) -> tuple[PartyPreferences, ...]: ...

    async def set_mine(
        self, actor: ActorContext, sender: InboundContact, choice: PreferenceChoice
    ) -> tuple[PartyPreferences, ...]: ...

    async def read_for_party(self, actor: ActorContext, party_id: UUID) -> PartyPreferences: ...

    async def set_for_party(
        self, actor: ActorContext, party_id: UUID, choice: PreferenceChoice
    ) -> PartyPreferences: ...


def checked(choice: PreferenceChoice) -> PreferenceChoice:
    if not choice.idempotency_key:
        raise ValueError("idempotency_key is required")
    validate_choice(
        category=choice.category,
        channel=choice.channel,
        consent_source=choice.consent_source,
        evidence=choice.evidence,
    )
    return choice
