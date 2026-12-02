"""Trusted-channel attestation of the contact point an inbound message came from.

A channel adapter (the WhatsApp agent, a future inbox) authenticates as its own
Principal and knows, from the provider webhook, which number or address sent the
message it is acting on. It may forward that fact in ``X-RE-Inbound-Contact`` as
``<channel>:<canonical value>`` (for example ``whatsapp:+18095550101``). The
header is admitted only when the authenticated actor holds the permission
``channels.attest_inbound_contact``; without it the request fails closed rather
than silently ignoring the claim. A model argument never produces this value:
the adapter copies the provider's sender identity.

The attestation is evidence, not authority. Owner transactions turn it into
authority only through a current possession-verified contact point (see
``request_engine.lock_inbound_contact_party_authority``).
"""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Header

from request_engine.platform.public_contacts import (
    PublicContactValidationError,
    normalize_public_contact_value,
)
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.principal_authority import CapabilityRequired

INBOUND_CONTACT_HEADER = "X-RE-Inbound-Contact"
ATTEST_INBOUND_CONTACT_PERMISSION = "channels.attest_inbound_contact"
INBOUND_CONTACT_CHANNELS = frozenset({"whatsapp", "phone", "email"})


class InboundContactInvalid(ValueError):
    """The inbound contact attestation is malformed."""


@dataclass(frozen=True, slots=True)
class InboundContact:
    channel: str
    normalized_value: str

    def __post_init__(self) -> None:
        if self.channel not in INBOUND_CONTACT_CHANNELS:
            raise InboundContactInvalid("unsupported inbound contact channel")
        try:
            canonical = normalize_public_contact_value(self.channel, self.normalized_value)
        except PublicContactValidationError as exc:
            raise InboundContactInvalid(str(exc)) from None
        if canonical != self.normalized_value:
            raise InboundContactInvalid("inbound contact value must be canonical")

    def audit_details(self) -> dict[str, str]:
        return {"channel": self.channel, "normalized_value": self.normalized_value}


def parse_inbound_contact(raw_value: str) -> InboundContact:
    channel, separator, value = raw_value.strip().partition(":")
    if not separator or not channel or not value:
        raise InboundContactInvalid("inbound contact must be '<channel>:<value>'")
    return InboundContact(channel=channel, normalized_value=value)


InboundContactHeader = Annotated[
    str | None,
    Header(
        alias=INBOUND_CONTACT_HEADER,
        max_length=320,
        description=(
            "Trusted channel attestation '<channel>:<canonical value>' of the sender of "
            "the inbound message this call acts on. Requires channels.attest_inbound_contact."
        ),
    ),
]


def admit_inbound_contact(raw_value: str | None, actor: ActorContext) -> InboundContact | None:
    """Return the admitted attestation, or None when the header is absent."""

    if raw_value is None:
        return None
    if not actor.allows(ATTEST_INBOUND_CONTACT_PERMISSION):
        raise CapabilityRequired(ATTEST_INBOUND_CONTACT_PERMISSION)
    return parse_inbound_contact(raw_value)


__all__ = [
    "ATTEST_INBOUND_CONTACT_PERMISSION",
    "INBOUND_CONTACT_HEADER",
    "InboundContact",
    "InboundContactHeader",
    "InboundContactInvalid",
    "admit_inbound_contact",
    "parse_inbound_contact",
]
