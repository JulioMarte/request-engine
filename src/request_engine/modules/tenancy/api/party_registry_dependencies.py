"""Shared inbound HTTP dependencies for the party registry routes.

`source_kind` is derived server-side from the effective authenticated actor:
a human principal is an operator; an integration/system principal acting
without an admitted acting-operator relay is the subject (§9.1). The
acting-operator relay is resolved upstream in the platform security stack, so
a relayed bot arrives here already as the operator actor. Platform and
technical-caller attribution come from `ActorContext.platform` and
`ActorContext.technical_principal_id`. No attribution value is ever read from
a request body or derived from a capability key.
"""

from typing import Annotated

from fastapi import Header

from request_engine.modules.tenancy.contracts.party_registry import PartySourceKind
from request_engine.platform.security.context import ActorContext, PrincipalKind

IdempotencyKey = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, max_length=250),
]


CHAT_PLATFORM = "chat"


def recorded_attribution(
    actor: ActorContext, sender: object | None
) -> tuple[PartySourceKind, str | None]:
    """(source_kind, platform) of an identity fact.

    With an admitted channel attestation the patient typed or photographed the value
    in a chat: the fact is the subject's own (``subject``, platform ``chat``). Without
    it the actor's own attribution applies unchanged.
    """

    if sender is not None:
        return PartySourceKind.SUBJECT, CHAT_PLATFORM
    return source_kind(actor), actor.platform


def source_kind(actor: ActorContext) -> PartySourceKind:
    """Derive authority attribution from the effective principal's kind.

    An AGENT Principal executes tenant operations under its own standing
    authority, so attribution-bearing changes it produces are operator-side
    facts. A business subject is a Party, never a security actor.
    """

    if actor.principal_kind in (PrincipalKind.HUMAN, PrincipalKind.AGENT):
        return PartySourceKind.OPERATOR
    return PartySourceKind.SUBJECT
