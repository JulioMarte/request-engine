"""F1 third-party authority routes under `/v1/parties`.

Staff commands (classification, possession, relationships, Representations)
are HUMAN-only: holding the capability is necessary but an AGENT/INTEGRATION
principal can never record authority facts. The staff read of a Party's links
(`parties.read_relationships`) is HUMAN-only too. Path identifiers map verbatim
into application commands; organization and principal come from ActorContext.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from request_engine.modules.tenancy.api.party_registry_dependencies import (
    IdempotencyKey,
    source_kind,
)
from request_engine.modules.tenancy.api.party_registry_models import PartyContactPointView
from request_engine.modules.tenancy.api.party_third_party_authority_models import (
    ClassifyContactPointBody,
    GrantPartyRepresentationBody,
    GrantRepresentationByHolderBody,
    HolderRepresentationGrantView,
    OwnRepresentationListView,
    OwnRepresentationView,
    PartyLinksView,
    PartyRelationshipView,
    PartyRepresentationGrantView,
    PartyRepresentationView,
    RecordPartyRelationshipBody,
    RevokeRepresentationByHolderBody,
    SenderPartyListView,
    SenderPartyView,
    VerifyContactPossessionBody,
    WithdrawalReasonBody,
)
from request_engine.modules.tenancy.application.commands import (
    classify_party_contact_point as classify,
)
from request_engine.modules.tenancy.application.commands import (
    party_contact_possession as possession,
)
from request_engine.modules.tenancy.application.commands import (
    party_relationships as relationships,
)
from request_engine.modules.tenancy.application.commands import (
    party_representations as representations,
)
from request_engine.modules.tenancy.application.commands.register_party import (
    RegisterPartyCommand,
    RegisterPartyHandler,
)
from request_engine.modules.tenancy.application.errors import (
    PartyAuthorityInputInvalid,
    PartyAuthorityStaffOnly,
)
from request_engine.modules.tenancy.application.queries import party_links
from request_engine.modules.tenancy.contracts.party_registry import PartyContactPointInput
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import ActorContext, PrincipalKind
from request_engine.platform.security.http import require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContact,
    InboundContactHeader,
    InboundContactInvalid,
    admit_inbound_contact,
    parse_inbound_contact,
)

ActorDependency = Callable[[Request], Awaitable[ActorContext]]

_CLASSIFY = "parties.classify_contact_point"
_POSSESSION = "parties.verify_contact_possession"
_RELATIONSHIPS = "parties.manage_relationships"
_REPRESENTATIONS = "parties.manage_representations"
_READ = "parties.read_relationships"
_HOLDER = "parties.authorize_representative"
_READ_OWN = "parties.read_own_representations"
_LOOKUP = "parties.lookup"
# Only the owner-specific outcomes; 400/403/422 keep the platform's standard responses.
_HOLDER_ERRORS: dict[str, dict[int | str, dict[str, object]]] = {
    "parties_representation_grant_by_holder": {
        409: {
            "model": ErrorEnvelope,
            "description": "party_representation_exists",
        },
    },
    "parties_representation_revoke_by_holder": {
        404: {
            "model": ErrorEnvelope,
            "description": "Not one of the holder's own authorized_contact Representations",
        },
    },
}


def _contact(raw: str) -> InboundContact:
    try:
        return parse_inbound_contact(raw)
    except InboundContactInvalid as exc:
        raise PartyAuthorityInputInvalid(f"representative_contact: {exc}") from None


def _require_sender(raw: str | None, actor: ActorContext) -> InboundContact:
    """The holder (or sender) is the attested inbound contact, never a body field."""

    sender = admit_inbound_contact(raw, actor)
    if sender is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="inbound_contact_required: send X-RE-Inbound-Contact for the sender",
        )
    return sender


def require_staff(actor: ActorContext, capability: str) -> None:
    """Capability first, then the HUMAN-only rule for third-party authority facts."""

    require_capability(actor, capability)
    if actor.principal_kind is not PrincipalKind.HUMAN:
        raise PartyAuthorityStaffOnly(actor.principal_id)


def add_party_third_party_authority_routes(
    router: APIRouter,
    *,
    contact_handler: classify.ClassifyPartyContactPointHandler,
    possession_handler: possession.ContactPossessionHandler,
    relationship_handler: relationships.PartyRelationshipHandler,
    representation_handler: representations.PartyRepresentationHandler,
    holder_handler: representations.HolderRepresentationHandler,
    register_handler: RegisterPartyHandler,
    links_reader: party_links.PartyLinksReader,
    sender_parties: party_links.SenderPartiesReader,
    authenticated_actor: ActorDependency,
) -> None:
    async def classify_route(
        party_id: UUID,
        contact_point_id: UUID,
        body: ClassifyContactPointBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> PartyContactPointView:
        require_staff(actor, _CLASSIFY)
        contact = await classify.classify_party_contact_point(
            contact_handler,
            classify.ClassifyPartyContactPointCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                party_id=party_id,
                contact_point_id=contact_point_id,
                role=body.role,
                belongs_to_party_id=body.belongs_to_party_id,
                idempotency_key=idempotency_key,
            ),
        )
        return PartyContactPointView.from_contract(contact)

    async def verify_possession_route(
        party_id: UUID,
        contact_point_id: UUID,
        body: VerifyContactPossessionBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> PartyContactPointView:
        require_staff(actor, _POSSESSION)
        contact = await possession.verify_contact_possession(
            possession_handler,
            possession.VerifyContactPossessionCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                party_id=party_id,
                contact_point_id=contact_point_id,
                provenance_reference=body.provenance_reference,
                idempotency_key=idempotency_key,
            ),
        )
        return PartyContactPointView.from_contract(contact)

    async def withdraw_possession_route(
        party_id: UUID,
        contact_point_id: UUID,
        body: WithdrawalReasonBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> PartyContactPointView:
        require_staff(actor, _POSSESSION)
        contact = await possession.withdraw_contact_possession(
            possession_handler,
            possession.WithdrawContactPossessionCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                party_id=party_id,
                contact_point_id=contact_point_id,
                reason=body.reason,
                idempotency_key=idempotency_key,
            ),
        )
        return PartyContactPointView.from_contract(contact)

    async def record_relationship_route(
        party_id: UUID,
        body: RecordPartyRelationshipBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> PartyRelationshipView:
        require_staff(actor, _RELATIONSHIPS)
        relationship = await relationships.record_party_relationship(
            relationship_handler,
            relationships.RecordPartyRelationshipCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                party_id=party_id,
                related_party_id=body.related_party_id,
                kind=body.kind,
                source=body.source,
                provenance_reference=body.provenance_reference,
                valid_until=body.valid_until,
                idempotency_key=idempotency_key,
            ),
        )
        return PartyRelationshipView.from_contract(relationship)

    async def revoke_relationship_route(
        party_id: UUID,
        relationship_id: UUID,
        body: WithdrawalReasonBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> PartyRelationshipView:
        require_staff(actor, _RELATIONSHIPS)
        relationship = await relationships.revoke_party_relationship(
            relationship_handler,
            relationships.RevokePartyRelationshipCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                party_id=party_id,
                relationship_id=relationship_id,
                reason=body.reason,
                idempotency_key=idempotency_key,
            ),
        )
        return PartyRelationshipView.from_contract(relationship)

    async def grant_representation_route(
        party_id: UUID,
        body: GrantPartyRepresentationBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> PartyRepresentationGrantView:
        require_staff(actor, _REPRESENTATIONS)
        valid_until = representations.resolve_grant_valid_until(
            valid_until=body.valid_until,
            minor_birth_date=body.minor_birth_date,
            authority_kind=body.authority_kind,
            grant_source=body.grant_source,
            today=datetime.now(UTC).date(),
        )
        granted = await representations.grant_party_representation(
            representation_handler,
            representations.GrantPartyRepresentationCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                represented_party_id=party_id,
                representative_party_id=body.representative_party_id,
                scopes=tuple(body.scopes),
                authority_kind=body.authority_kind,
                grant_source=body.grant_source,
                provenance_reference=body.provenance_reference,
                valid_until=valid_until,
                relationship_id=body.relationship_id,
                idempotency_key=idempotency_key,
            ),
        )
        return PartyRepresentationGrantView(
            representations=tuple(PartyRepresentationView.from_contract(r) for r in granted)
        )

    async def revoke_representation_route(
        party_id: UUID,
        representation_id: UUID,
        body: WithdrawalReasonBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> PartyRepresentationView:
        require_staff(actor, _REPRESENTATIONS)
        revoked = await representations.revoke_party_representation(
            representation_handler,
            representations.RevokePartyRepresentationCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                represented_party_id=party_id,
                representation_id=representation_id,
                reason=body.reason,
                idempotency_key=idempotency_key,
            ),
        )
        return PartyRepresentationView.from_contract(revoked)

    async def list_links_route(
        party_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
    ) -> PartyLinksView:
        # Staff-only like the commands (third-party-identity.md): it names every
        # relationship and representative of a client; the assistant never needs it.
        require_staff(actor, _READ)
        links = await party_links.read_party_links(
            links_reader,
            party_links.PartyLinksQuery(organization_id=actor.organization_id, party_id=party_id),
        )
        response.headers["Cache-Control"] = "no-store"
        return PartyLinksView.from_contract(links)

    async def grant_by_holder_route(
        body: GrantRepresentationByHolderBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> HolderRepresentationGrantView:
        require_capability(actor, _HOLDER)
        holder_contact = _require_sender(inbound_contact, actor)
        representative_contact = _contact(body.representative_contact)
        name = body.representative_display_name.strip()
        grant = await representations.grant_representation_by_holder(
            holder_handler,
            register_handler,
            representations.GrantRepresentationByHolderCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                holder_contact=holder_contact,
                representative_contact=representative_contact,
                representative_display_name=name,
                scopes=tuple(body.scopes),
                valid_days=body.valid_days,
                idempotency_key=idempotency_key,
            ),
            RegisterPartyCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                display_name=name,
                source_kind=source_kind(actor),
                idempotency_key=f"holder-grant:{idempotency_key}:representative",
                contact_points=(
                    PartyContactPointInput(
                        representative_contact.channel, representative_contact.normalized_value
                    ),
                ),
                platform=actor.platform,
                technical_principal_id=actor.technical_principal_id,
            ),
        )
        return HolderRepresentationGrantView.from_contract(grant)

    async def revoke_by_holder_route(
        representation_id: UUID,
        body: RevokeRepresentationByHolderBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> PartyRepresentationView:
        require_capability(actor, _HOLDER)
        revoked = await representations.revoke_representation_by_holder(
            holder_handler,
            representations.RevokeRepresentationByHolderCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                holder_contact=_require_sender(inbound_contact, actor),
                representation_id=representation_id,
                reason=body.reason,
                idempotency_key=idempotency_key,
            ),
        )
        return PartyRepresentationView.from_contract(revoked)

    async def list_mine_route(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
        inbound_contact: InboundContactHeader = None,
    ) -> OwnRepresentationListView:
        require_capability(actor, _READ_OWN)
        response.headers["Cache-Control"] = "no-store"
        items = await holder_handler.list_own(
            actor.organization_id, _require_sender(inbound_contact, actor)
        )
        return OwnRepresentationListView(
            items=tuple(OwnRepresentationView.from_contract(item) for item in items)
        )

    async def list_sender_parties_route(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
        inbound_contact: InboundContactHeader = None,
        name: Annotated[str | None, Query(min_length=1, max_length=120)] = None,
    ) -> SenderPartyListView:
        require_capability(actor, _LOOKUP)
        response.headers["Cache-Control"] = "no-store"
        items = await sender_parties.list_sender_parties(
            actor.organization_id,
            _require_sender(inbound_contact, actor),
            name.strip() if name and name.strip() else None,
        )
        return SenderPartyListView(items=tuple(SenderPartyView.from_contract(i) for i in items))

    holder_routes: tuple[
        tuple[str, Callable[..., Awaitable[object]], str, str, str, type, int], ...
    ] = (
        (
            "/representations/by-holder-contact",
            grant_by_holder_route,
            _HOLDER,
            "parties_representation_grant_by_holder",
            "POST",
            HolderRepresentationGrantView,
            status.HTTP_201_CREATED,
        ),
        (
            "/mine",
            list_sender_parties_route,
            _LOOKUP,
            "parties_list_mine",
            "GET",
            SenderPartyListView,
            status.HTTP_200_OK,
        ),
        (
            "/representations/mine",
            list_mine_route,
            _READ_OWN,
            "parties_representations_list_mine",
            "GET",
            OwnRepresentationListView,
            status.HTTP_200_OK,
        ),
        (
            "/representations/{representation_id}/revoke-by-holder-contact",
            revoke_by_holder_route,
            _HOLDER,
            "parties_representation_revoke_by_holder",
            "POST",
            PartyRepresentationView,
            status.HTTP_200_OK,
        ),
    )
    # Fixed paths first so "representations" is never parsed as a party_id.
    for (
        path,
        endpoint,
        capability,
        operation_id,
        method,
        response_model,
        status_code,
    ) in holder_routes:
        add_capability_route(
            router,
            path,
            endpoint,
            capability=capability,
            methods=[method],
            operation_id=operation_id,
            response_model=response_model,
            status_code=status_code,
            responses=_HOLDER_ERRORS.get(operation_id, {}),
        )

    contact_path = "/{party_id}/contact-points/{contact_point_id}"
    routes: tuple[tuple[str, Callable[..., Awaitable[object]], str, str, str, type, int], ...] = (
        (
            f"{contact_path}/classify",
            classify_route,
            _CLASSIFY,
            "parties_classify_contact_point",
            "POST",
            PartyContactPointView,
            status.HTTP_200_OK,
        ),
        (
            f"{contact_path}/verify-possession",
            verify_possession_route,
            _POSSESSION,
            "parties_verify_contact_possession",
            "POST",
            PartyContactPointView,
            status.HTTP_200_OK,
        ),
        (
            f"{contact_path}/withdraw-possession",
            withdraw_possession_route,
            _POSSESSION,
            "parties_withdraw_contact_possession",
            "POST",
            PartyContactPointView,
            status.HTTP_200_OK,
        ),
        (
            "/{party_id}/relationships",
            record_relationship_route,
            _RELATIONSHIPS,
            "parties_relationship_record",
            "POST",
            PartyRelationshipView,
            status.HTTP_201_CREATED,
        ),
        (
            "/{party_id}/relationships/{relationship_id}/revoke",
            revoke_relationship_route,
            _RELATIONSHIPS,
            "parties_relationship_revoke",
            "POST",
            PartyRelationshipView,
            status.HTTP_200_OK,
        ),
        (
            "/{party_id}/representations",
            grant_representation_route,
            _REPRESENTATIONS,
            "parties_representation_grant",
            "POST",
            PartyRepresentationGrantView,
            status.HTTP_201_CREATED,
        ),
        (
            "/{party_id}/representations/{representation_id}/revoke",
            revoke_representation_route,
            _REPRESENTATIONS,
            "parties_representation_revoke",
            "POST",
            PartyRepresentationView,
            status.HTTP_200_OK,
        ),
        (
            "/{party_id}/relationships",
            list_links_route,
            _READ,
            "parties_relationships_list",
            "GET",
            PartyLinksView,
            status.HTTP_200_OK,
        ),
    )
    for path, endpoint, capability, operation_id, method, response_model, status_code in routes:
        add_capability_route(
            router,
            path,
            endpoint,
            capability=capability,
            methods=[method],
            operation_id=operation_id,
            response_model=response_model,
            status_code=status_code,
        )
