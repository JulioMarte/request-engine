"""Recipient preferences and consent per category and channel (N2, pure).

Design: ``request-engine-app/docs/planes/notificaciones-genericas.md`` §2.4. A person's
choice is stored per (party, category, channel); ``channel = "*"`` is the whole
category and a channel row overrides it for that channel. The purpose catalog gives each
purpose its category:

* ``transactional`` can never be switched off (no row is accepted for it);
* ``billing`` and ``reminders`` are sent unless the person opted out (today's behavior);
* ``promotional`` needs an explicit opt-in (none of the engine's purposes is promotional
  yet).

Consent sources: ``patient_chat`` (the person said it to the assistant: holder
authority), ``staff``, ``integration``, ``import``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from request_engine.modules.communications.domain.errors import CommunicationsError
from request_engine.modules.communications.domain.purpose_catalog import (
    ALL_CHANNELS,
    PURPOSES_BY_KEY,
    PurposeCategory,
)

SWITCHABLE_CATEGORIES: Final = ("billing", "reminders", "promotional")
PREFERENCE_CHANNELS: Final = ("*", *ALL_CHANNELS)
CONSENT_SOURCES: Final = ("patient_chat", "staff", "integration", "import")
OPT_IN_REQUIRED: Final = frozenset({"promotional"})
MAX_EVIDENCE_LENGTH = 500

REFUSAL_OPTED_OUT = "opted_out"
REFUSAL_NO_CONSENT = "no_consent"


class PreferenceInvalid(CommunicationsError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class Preference:
    category: str
    channel: str
    opted_in: bool
    consent_source: str
    consent_at: datetime
    evidence: str | None
    revision: int


def purpose_category(purpose: str) -> str | None:
    """The catalog category of a purpose; None for purposes outside the catalog."""

    spec = PURPOSES_BY_KEY.get(purpose)
    return spec.category.value if spec is not None else None


def validate_choice(
    *, category: str, channel: str, consent_source: str, evidence: str | None
) -> None:
    if category == PurposeCategory.TRANSACTIONAL.value:
        raise PreferenceInvalid(
            "preference_category_not_switchable",
            "transactional notices (appointment changes, queue calls) cannot be switched off",
        )
    if category not in SWITCHABLE_CATEGORIES:
        raise PreferenceInvalid("preference_invalid", f"unknown category: {category}")
    if channel not in PREFERENCE_CHANNELS:
        raise PreferenceInvalid("preference_invalid", f"unknown channel: {channel}")
    if consent_source not in CONSENT_SOURCES:
        raise PreferenceInvalid("preference_invalid", f"unknown consent source: {consent_source}")
    if evidence is not None and not 1 <= len(evidence) <= MAX_EVIDENCE_LENGTH:
        raise PreferenceInvalid("preference_invalid", "evidence must be 1-500 characters")


def category_refusal(category: str | None, choices: Mapping[str, bool]) -> str | None:
    """Refusal for the whole category (``choices``: channel -> opted_in for this party
    and category). None = may be sent (on some channel)."""

    if category is None or category == PurposeCategory.TRANSACTIONAL.value:
        return None
    whole = choices.get("*")
    if whole is False:
        return REFUSAL_OPTED_OUT
    if category in OPT_IN_REQUIRED and whole is not True and not any(choices.values()):
        return REFUSAL_NO_CONSENT
    return None


def refused_channels(
    category: str | None, choices: Mapping[str, bool], channels: Iterable[str]
) -> frozenset[str]:
    """Channels of a ladder this person refused for the category."""

    if category is None or category == PurposeCategory.TRANSACTIONAL.value:
        return frozenset()
    default = choices.get("*", category not in OPT_IN_REQUIRED)
    return frozenset(channel for channel in channels if not choices.get(channel, default))
