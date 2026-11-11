"""Public tenancy party registry HTTP surface composition (`parties.*`)."""

from typing import Annotated, Protocol
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status

from request_engine.modules.tenancy.api.party_contact_point_routes import (
    add_party_contact_point_routes,
)
from request_engine.modules.tenancy.api.party_lookup_routes import add_party_lookup_routes
from request_engine.modules.tenancy.api.party_registry_dependencies import (
    IdempotencyKey,
    source_kind,
)
from request_engine.modules.tenancy.api.party_registry_errors import (
    PartyRegistryInputInvalid,
)
from request_engine.modules.tenancy.api.party_registry_models import (
    RegisteredPartyView,
    RegisterPartyBody,
)
from request_engine.modules.tenancy.application.commands.add_party_contact_point import (
    AddPartyContactPointHandler,
)
from request_engine.modules.tenancy.application.commands.confirm_party_contact_point import (
    ConfirmPartyContactPointHandler,
)
from request_engine.modules.tenancy.application.commands.register_party import (
    RegisterPartyCommand,
    RegisterPartyHandler,
    register_party,
)
from request_engine.modules.tenancy.application.queries.lookup_parties import PartyLookupReader
from request_engine.modules.tenancy.contracts.party_registry import (
    PartyContactPointInput,
    PartyDocumentInput,
)
from request_engine.modules.tenancy.domain.party_identity import normalize_party_contact_value
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContact,
    InboundContactHeader,
    admit_inbound_contact,
)


class InboundContactAttestation(Protocol):
    async def attest(
        self, *, organization_id: UUID, principal_id: UUID, contact: InboundContact
    ) -> UUID | None: ...


def _require_explicit_sender_ownership(body: RegisterPartyBody, sender: InboundContact) -> None:
    """A channel adapter must say whose number the sender's own number is (migration 0020).

    «Para mi hija Ana» registers Ana with the number that writes: unless that row is marked
    ``listed_for_another``, the next attested message would make the sender the possessor of
    Ana's record (holder authority over Ana). Fail closed instead of guessing.
    """

    for item in body.contact_points:
        if item.listed_for_another is not None or item.channel != sender.channel:
            continue
        try:
            normalized = normalize_party_contact_value(item.channel, item.value)
        except ValueError:
            continue  # the command reports the malformed value
        if normalized == sender.normalized_value:
            raise PartyRegistryInputInvalid(
                "listed_for_another is required for the sender's own number: true when "
                "the Party being registered is somebody else, false when it is the sender"
            )


def add_party_registry_routes(
    router: APIRouter,
    *,
    register_handler: RegisterPartyHandler,
    add_contact_point_handler: AddPartyContactPointHandler,
    confirm_handler: ConfirmPartyContactPointHandler,
    lookup_reader: PartyLookupReader,
    actor_resolver: ActorResolver,
    attestation: InboundContactAttestation | None = None,
) -> None:
    async def authenticated_actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def register_party_route(
        body: RegisterPartyBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> RegisteredPartyView:
        require_capability(actor, "parties.register")
        sender = admit_inbound_contact(inbound_contact, actor)
        if sender is not None:
            _require_explicit_sender_ownership(body, sender)
        try:
            party = await register_party(
                register_handler,
                RegisterPartyCommand(
                    organization_id=actor.organization_id,
                    principal_id=actor.principal_id,
                    party_kind=body.party_kind,
                    display_name=body.display_name,
                    source_kind=source_kind(actor),
                    idempotency_key=idempotency_key,
                    contact_points=tuple(
                        PartyContactPointInput(
                            item.channel, item.value, bool(item.listed_for_another)
                        )
                        for item in body.contact_points
                    ),
                    documents=tuple(
                        PartyDocumentInput(item.kind, item.value, item.authority)
                        for item in body.documents
                    ),
                    platform=actor.platform,
                    technical_principal_id=actor.technical_principal_id,
                ),
            )
        except ValueError as error:
            raise PartyRegistryInputInvalid(str(error)) from None
        if sender is not None and attestation is not None:
            # E5: a Party registered from this very WhatsApp number; the attestation
            # rule decides (exactly one own holder, nobody possessing it yet).
            await attestation.attest(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                contact=sender,
            )
        return RegisteredPartyView.from_contract(party)

    add_capability_route(
        router,
        "",
        register_party_route,
        capability="parties.register",
        methods=["POST"],
        operation_id="parties_register",
        tool_name="parties_register",
        tool_audiences=("operator",),
        summary="Register a Party",
        description=(
            "Register a new person or organization Party (customer, patient, client) "
            "in this business, with optional contact points and identity documents. "
            "Look the Party up first to avoid creating a duplicate."
        ),
        response_model=RegisteredPartyView,
        status_code=status.HTTP_201_CREATED,
    )
    add_party_contact_point_routes(
        router,
        add_contact_point_handler=add_contact_point_handler,
        confirm_handler=confirm_handler,
        authenticated_actor=authenticated_actor,
    )
    add_party_lookup_routes(
        router,
        lookup_reader=lookup_reader,
        authenticated_actor=authenticated_actor,
    )
