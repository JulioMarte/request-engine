"""T2 routes: the patient's own platform profile (S0d proof ``subject_channel_consent``).

Only a trusted channel adapter (the WhatsApp assistant, an AGENT/INTEGRATION principal)
asserts this proof, with the sender attested in ``X-RE-Inbound-Contact``; a person's
session cannot (``operator_document_witness`` is the human proof). Organization, principal
and sender never come from the body.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from request_engine.modules.tenancy.api.identity_exchange_errors import IdentityExchangeInputInvalid
from request_engine.modules.tenancy.api.party_registry_dependencies import (
    IdempotencyKey,
    source_kind,
)
from request_engine.modules.tenancy.application.identity_exchange_errors import (
    SubjectChannelAdapterRequired,
)
from request_engine.modules.tenancy.application.subject_profile import (
    SubjectConsent,
    SubjectProfileCommand,
    SubjectProfileHandler,
    SubjectProfileQuery,
    validate_subject_command,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import ActorContext, PrincipalKind
from request_engine.platform.security.http import require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContact,
    InboundContactHeader,
    admit_inbound_contact,
)

ActorDependency = Callable[[Request], Awaitable[ActorContext]]
_LOOKUP = "identity_exchange.subject_lookup"
_CONSENT = "identity_exchange.subject_consent"


class SubjectConsentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    consent_text: str = Field(
        min_length=1,
        max_length=2000,
        description="The exact question or confirmation the patient was shown.",
    )
    consent_message_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="Id of the patient's answering message in the channel (apps/channels).",
    )
    consented_at: AwareDatetime | None = Field(
        default=None, description="When the patient answered (defaults to now)."
    )


class SubjectProfileStatusView(BaseModel):
    reuse_available: bool = Field(
        description="A platform profile can be offered to this first-time sender here."
    )
    save_available: bool = Field(
        description="The sender holds an own number here and has no platform profile yet."
    )


class SubjectProfileSavedView(BaseModel):
    status: Literal["saved"] = "saved"


class SubjectProfileAdoptedView(BaseModel):
    party_id: str
    display_name: str
    consented_fields: tuple[str, ...]


class SubjectProfileRevokedView(BaseModel):
    status: Literal["accepted"] = "accepted"


_ERRORS: dict[str, dict[int | str, dict[str, object]]] = {
    "identity_exchange_subject_profile_save": {
        403: {"model": ErrorEnvelope, "description": "holder_contact_required"},
        409: {"model": ErrorEnvelope, "description": "identity_exchange_identity_conflict"},
    },
    "identity_exchange_subject_profile_adopt": {
        409: {
            "model": ErrorEnvelope,
            "description": "platform_profile_unavailable (one outcome for every reason)",
        },
    },
}


def _sender(raw: str | None, actor: ActorContext) -> InboundContact:
    if actor.principal_kind is PrincipalKind.HUMAN:
        raise SubjectChannelAdapterRequired(
            "subject_channel_consent is asserted only by a trusted channel adapter"
        )
    sender = admit_inbound_contact(raw, actor)
    if sender is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="inbound_contact_required: send X-RE-Inbound-Contact for the sender",
        )
    return sender


def add_subject_profile_routes(
    router: APIRouter,
    *,
    handler: SubjectProfileHandler,
    authenticated_actor: ActorDependency,
) -> None:
    def command(
        actor: ActorContext, sender: InboundContact, body: SubjectConsentBody, key: str
    ) -> SubjectProfileCommand:
        consented_at: datetime | None = body.consented_at
        try:
            return validate_subject_command(
                SubjectProfileCommand(
                    organization_id=actor.organization_id,
                    principal_id=actor.principal_id,
                    sender=sender,
                    consent=SubjectConsent(
                        text=body.consent_text,
                        message_id=body.consent_message_id,
                        consented_at=consented_at,
                    ),
                    idempotency_key=key,
                    source_kind=source_kind(actor),
                    platform=actor.platform,
                    technical_principal_id=actor.technical_principal_id,
                )
            )
        except ValueError as error:
            raise IdentityExchangeInputInvalid(str(error)) from None

    async def status_route(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
        inbound_contact: InboundContactHeader = None,
    ) -> SubjectProfileStatusView:
        require_capability(actor, _LOOKUP)
        sender = _sender(inbound_contact, actor)
        response.headers["Cache-Control"] = "no-store"
        result = await handler.status(
            SubjectProfileQuery(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                sender=sender,
            )
        )
        return SubjectProfileStatusView(
            reuse_available=result.reuse_available, save_available=result.save_available
        )

    async def save_route(
        body: SubjectConsentBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> SubjectProfileSavedView:
        require_capability(actor, _CONSENT)
        sender = _sender(inbound_contact, actor)
        await handler.save(command(actor, sender, body, idempotency_key))
        return SubjectProfileSavedView()

    async def adopt_route(
        body: SubjectConsentBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> SubjectProfileAdoptedView:
        require_capability(actor, _CONSENT)
        sender = _sender(inbound_contact, actor)
        adopted = await handler.adopt(command(actor, sender, body, idempotency_key))
        return SubjectProfileAdoptedView(
            party_id=str(adopted.party_id),
            display_name=adopted.display_name,
            consented_fields=adopted.consented_fields,
        )

    async def revoke_route(
        body: SubjectConsentBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> SubjectProfileRevokedView:
        require_capability(actor, _CONSENT)
        sender = _sender(inbound_contact, actor)
        await handler.revoke(command(actor, sender, body, idempotency_key))
        return SubjectProfileRevokedView()

    routes: tuple[tuple[str, Callable[..., Awaitable[object]], str, str, str, type, int], ...] = (
        (
            "/subject-profile",
            status_route,
            _LOOKUP,
            "identity_exchange_subject_profile_status",
            "GET",
            SubjectProfileStatusView,
            status.HTTP_200_OK,
        ),
        (
            "/subject-profile",
            save_route,
            _CONSENT,
            "identity_exchange_subject_profile_save",
            "POST",
            SubjectProfileSavedView,
            status.HTTP_201_CREATED,
        ),
        (
            "/subject-profile/adoptions",
            adopt_route,
            _CONSENT,
            "identity_exchange_subject_profile_adopt",
            "POST",
            SubjectProfileAdoptedView,
            status.HTTP_201_CREATED,
        ),
        (
            "/subject-profile/revocations",
            revoke_route,
            _CONSENT,
            "identity_exchange_subject_profile_revoke",
            "POST",
            SubjectProfileRevokedView,
            status.HTTP_200_OK,
        ),
    )
    for path, endpoint, capability, operation_id, method, model, code in routes:
        add_capability_route(
            router,
            path,
            endpoint,
            capability=capability,
            methods=[method],
            operation_id=operation_id,
            response_model=model,
            status_code=code,
            responses=_ERRORS.get(operation_id, {}),
        )
