from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request

from request_engine.modules.catalog.api.operational_profile_models import (
    LocationBody,
    LocationContactsBody,
    LocationUpdateBody,
)
from request_engine.modules.catalog.api.operational_views import (
    CreatedLocationView,
    LocationPublicContactsView,
    UpdatedLocationView,
)
from request_engine.modules.catalog.application.commands.create_location import (
    CreateLocationCommand,
    CreateLocationHandler,
    create_location,
)
from request_engine.modules.catalog.application.commands.set_location_public_contacts import (
    LocationPublicContactInput,
    SetLocationPublicContactsCommand,
    SetLocationPublicContactsHandler,
    set_location_public_contacts,
)
from request_engine.modules.catalog.application.commands.update_location_operational_info import (
    UpdateLocationOperationalInfoCommand,
    UpdateLocationOperationalInfoHandler,
    update_location_operational_info,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability

IdempotencyKey = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, max_length=250),
]


def create_operational_profile_router(
    *,
    create_handler: CreateLocationHandler,
    update_handler: UpdateLocationOperationalInfoHandler,
    contacts_handler: SetLocationPublicContactsHandler,
    actor_resolver: ActorResolver,
) -> APIRouter:
    router = APIRouter(prefix="/v1/operations/locations", tags=["operations"])

    async def actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def create(
        body: LocationBody,
        key: IdempotencyKey,
        current: Annotated[ActorContext, Depends(actor)],
    ) -> CreatedLocationView:
        require_capability(current, "catalog.manage")
        result = await create_location(
            create_handler,
            CreateLocationCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                idempotency_key=key,
                **body.model_dump(),
            ),
        )
        return CreatedLocationView.model_validate(result)

    async def update(
        location_id: UUID,
        body: LocationUpdateBody,
        key: IdempotencyKey,
        current: Annotated[ActorContext, Depends(actor)],
    ) -> UpdatedLocationView:
        require_capability(current, "catalog.manage")
        result = await update_location_operational_info(
            update_handler,
            UpdateLocationOperationalInfoCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                location_id=location_id,
                idempotency_key=key,
                directions_provided="directions" in body.model_fields_set,
                **body.model_dump(),
            ),
        )
        return UpdatedLocationView.model_validate(result)

    async def contacts(
        location_id: UUID,
        body: LocationContactsBody,
        key: IdempotencyKey,
        current: Annotated[ActorContext, Depends(actor)],
    ) -> LocationPublicContactsView:
        require_capability(current, "catalog.manage")
        values = tuple(
            LocationPublicContactInput(item.channel, item.value, item.label)
            for item in body.contacts
        )
        result = await set_location_public_contacts(
            contacts_handler,
            SetLocationPublicContactsCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                authority_party_id=body.authority_party_id,
                location_id=location_id,
                contacts=values,
                idempotency_key=key,
            ),
        )
        return LocationPublicContactsView.model_validate(result)

    add_capability_route(
        router,
        "",
        create,
        capability="catalog.manage",
        methods=["POST"],
        operation_id="catalog_location_create",
        response_model=CreatedLocationView,
    )
    add_capability_route(
        router,
        "/{location_id}",
        update,
        capability="catalog.manage",
        methods=["PATCH"],
        operation_id="catalog_location_update",
        response_model=UpdatedLocationView,
    )
    add_capability_route(
        router,
        "/{location_id}/contacts",
        contacts,
        capability="catalog.manage",
        methods=["PUT"],
        operation_id="catalog_location_contacts_update",
        response_model=LocationPublicContactsView,
    )
    return router
