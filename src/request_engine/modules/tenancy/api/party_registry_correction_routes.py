"""Operator-granted party correction routes (`parties.rename`, `parties.add_document`)."""

from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status

from request_engine.modules.tenancy.api.party_registry_dependencies import (
    IdempotencyKey,
    recorded_attribution,
    source_kind,
)
from request_engine.modules.tenancy.api.party_registry_errors import (
    PartyRegistryInputInvalid,
)
from request_engine.modules.tenancy.api.party_registry_models import (
    AddedPartyIdentityDocumentView,
    AddPartyDocumentBody,
    RegisteredPartyView,
    RenamePartyBody,
)
from request_engine.modules.tenancy.application.commands import (
    add_party_document,
    rename_party,
)
from request_engine.modules.tenancy.application.errors import PartyDocumentConflict
from request_engine.modules.tenancy.domain.party_identity import identity_document_warnings
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    admit_inbound_contact,
)

ActorDependency = Callable[[Request], Awaitable[ActorContext]]


def add_party_correction_routes(
    router: APIRouter,
    *,
    rename_handler: rename_party.RenamePartyHandler,
    add_document_handler: add_party_document.AddPartyDocumentHandler,
    authenticated_actor: ActorDependency,
) -> None:
    async def rename_route(
        party_id: UUID,
        body: RenamePartyBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> RegisteredPartyView:
        require_capability(actor, "parties.rename")
        sender = admit_inbound_contact(inbound_contact, actor)
        try:
            party = await rename_party.rename_party(
                rename_handler,
                rename_party.RenamePartyCommand(
                    organization_id=actor.organization_id,
                    principal_id=actor.principal_id,
                    party_id=party_id,
                    display_name=body.display_name,
                    idempotency_key=idempotency_key,
                    source_kind=source_kind(actor),
                    platform=actor.platform,
                    technical_principal_id=actor.technical_principal_id,
                    holder_contact=sender,
                ),
            )
        except ValueError as error:
            raise PartyRegistryInputInvalid(str(error)) from None
        return RegisteredPartyView.from_contract(party)

    async def add_document_route(
        party_id: UUID,
        body: AddPartyDocumentBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> AddedPartyIdentityDocumentView:
        require_capability(actor, "parties.add_document")
        sender = admit_inbound_contact(inbound_contact, actor)
        recorded_source, platform = recorded_attribution(actor, sender)
        try:
            document = await add_party_document.add_party_document(
                add_document_handler,
                add_party_document.AddPartyDocumentCommand(
                    organization_id=actor.organization_id,
                    principal_id=actor.principal_id,
                    party_id=party_id,
                    kind=body.kind,
                    value=body.value,
                    authority=body.authority,
                    source_kind=recorded_source,
                    idempotency_key=idempotency_key,
                    platform=platform,
                    technical_principal_id=actor.technical_principal_id,
                    holder_contact=sender,
                ),
            )
        except ValueError as error:
            raise PartyRegistryInputInvalid(str(error)) from None
        except PartyDocumentConflict as conflict:
            # Race backstop: a chat sender never learns which other record holds a value.
            if sender is None or conflict.existing_party_id in (None, party_id):
                raise
            raise PartyDocumentConflict(
                "identity document value already registered for another party",
                conflict="value_held_by_other_party",
            ) from None
        return AddedPartyIdentityDocumentView.added(
            document, identity_document_warnings(document.kind, document.normalized_value)
        )

    add_capability_route(
        router,
        "/{party_id}/rename",
        rename_route,
        capability="parties.rename",
        methods=["POST"],
        response_model=RegisteredPartyView,
    )
    add_capability_route(
        router,
        "/{party_id}/documents",
        add_document_route,
        capability="parties.add_document",
        methods=["POST"],
        response_model=AddedPartyIdentityDocumentView,
        status_code=status.HTTP_201_CREATED,
    )
