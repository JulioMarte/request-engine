from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, status

from request_engine.modules.requests.api.models import (
    CancelRequestBody,
    CompleteRequestBody,
    FailRequestBody,
    RecordRequestResultBody,
    RequestView,
    SubmitRequestBody,
    SubmittedRequestView,
)
from request_engine.modules.requests.application.commands.cancel_request import (
    CancelRequestCommand,
    CancelRequestHandler,
    cancel_request,
)
from request_engine.modules.requests.application.commands.complete_request import (
    CompleteRequestCommand,
    CompleteRequestHandler,
    complete_request,
)
from request_engine.modules.requests.application.commands.create_request import (
    CreateRequestCommand,
    CreateRequestHandler,
    create_request,
)
from request_engine.modules.requests.application.commands.fail_request import (
    FailRequestCommand,
    FailRequestHandler,
    fail_request,
)
from request_engine.modules.requests.application.commands.record_request_result import (
    RecordRequestResultCommand,
    RecordRequestResultHandler,
    record_request_result,
)
from request_engine.modules.requests.application.errors import RequestNotFound
from request_engine.modules.requests.application.queries.get_request_status import (
    RequestReader,
    get_request_status,
)
from request_engine.modules.requests.application.queries.resolve_request_definition import (
    RequestDefinitionResolver,
    resolve_request_definition,
)
from request_engine.modules.requests.contracts.request import (
    ExternalCorrelationInput,
    RequestParticipantInput,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    admit_inbound_contact,
)

IdempotencyKey = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, max_length=250),
]


def create_router(
    *,
    create_handler: CreateRequestHandler,
    record_result_handler: RecordRequestResultHandler,
    complete_handler: CompleteRequestHandler,
    cancel_handler: CancelRequestHandler,
    fail_handler: FailRequestHandler,
    reader: RequestReader,
    definition_resolver: RequestDefinitionResolver,
    actor_resolver: ActorResolver,
    include_internal: bool = False,
) -> APIRouter:
    """Build the Request HTTP surface.

    Public compositions omit internal processing commands entirely. Trusted
    integration compositions may opt in explicitly instead of relying on
    OpenAPI hiding as a security boundary.
    """

    router = APIRouter(prefix="/v1/requests", tags=["requests"])

    async def authenticated_actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def submit_request(
        request_key: str,
        body: SubmitRequestBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> SubmittedRequestView:
        require_capability(actor, "requests.submit")
        sender = admit_inbound_contact(inbound_contact, actor)
        resolved = await resolve_request_definition(
            definition_resolver,
            organization_id=actor.organization_id,
            request_key=request_key,
            version=body.definition_version,
        )
        request = await create_request(
            create_handler,
            CreateRequestCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                request_definition_version_id=resolved.id,
                payload=body.payload,
                requester_party_id=body.requester_party_id,
                recipient_party_id=body.recipient_party_id,
                participants=tuple(
                    RequestParticipantInput(party_id=item.party_id, role_key=item.role_key)
                    for item in body.participants
                ),
                correlations=tuple(
                    ExternalCorrelationInput(
                        correlation_kind=item.correlation_kind,
                        provider_key=item.provider_key,
                        external_key=item.external_key,
                    )
                    for item in body.correlations
                ),
                idempotency_key=idempotency_key,
                allow_party_override=actor.allows("requests.party_override"),
                inbound_contact=sender,
            ),
        )
        return SubmittedRequestView(
            request_key=resolved.request_key,
            definition_version=resolved.version,
            request=RequestView.from_contract(request),
        )

    async def read_request(
        request_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
    ) -> RequestView:
        require_capability(actor, "requests.read")
        request = await get_request_status(
            reader,
            organization_id=actor.organization_id,
            principal_id=actor.principal_id,
            request_id=request_id,
            allow_party_override=actor.allows("requests.party_override"),
        )
        if request is None:
            raise RequestNotFound(request_id)
        return RequestView.from_contract(request)

    async def record_result(
        request_id: UUID,
        body: RecordRequestResultBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> RequestView:
        require_capability(actor, "requests.record_result")
        request = await record_request_result(
            record_result_handler,
            RecordRequestResultCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                request_id=request_id,
                result_payload=body.result_payload,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
            ),
        )
        return RequestView.from_contract(request)

    async def complete(
        request_id: UUID,
        body: CompleteRequestBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> RequestView:
        require_capability(actor, "requests.complete")
        request = await complete_request(
            complete_handler,
            CompleteRequestCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                request_id=request_id,
                result_payload=body.result_payload,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
            ),
        )
        return RequestView.from_contract(request)

    async def cancel(
        request_id: UUID,
        body: CancelRequestBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> RequestView:
        require_capability(actor, "requests.cancel")
        request = await cancel_request(
            cancel_handler,
            CancelRequestCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                request_id=request_id,
                reason=body.reason,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
                allow_party_override=actor.allows("requests.party_override"),
            ),
        )
        return RequestView.from_contract(request)

    async def fail(
        request_id: UUID,
        body: FailRequestBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> RequestView:
        require_capability(actor, "requests.fail")
        request = await fail_request(
            fail_handler,
            FailRequestCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                request_id=request_id,
                error_class=body.error_class,
                details=body.details,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
            ),
        )
        return RequestView.from_contract(request)

    add_capability_route(
        router,
        "/definitions/{request_key}/submit",
        submit_request,
        capability="requests.submit",
        methods=["POST"],
        operation_id="requests_submit",
        tool_name="requests_submit",
        tool_audiences=("operator",),
        summary="Submit a business Request",
        description=(
            "Submit a durable business Request against an active Request definition "
            "version, with a payload that matches that version's schema."
        ),
        response_model=SubmittedRequestView,
        status_code=status.HTTP_201_CREATED,
        responses={
            404: {"model": ErrorEnvelope, "description": "Definition or exact version not found"},
            409: {
                "model": ErrorEnvelope,
                "description": "Inactive definition, correlation or idempotency conflict",
            },
            422: {
                "model": ErrorEnvelope,
                "description": "Invalid input payload or referenced Party",
            },
            500: {
                "model": ErrorEnvelope,
                "description": "Definition schema invalid; operator intervention required",
            },
        },
    )
    add_capability_route(
        router,
        "/{request_id}",
        read_request,
        capability="requests.read",
        methods=["GET"],
        operation_id="requests_read",
        tool_name="requests_read",
        tool_audiences=("operator",),
        summary="Read a business Request",
        description="Read the current state of one submitted business Request.",
        response_model=RequestView,
        responses={
            404: {"model": ErrorEnvelope, "description": "Request not found"},
            422: {"model": ErrorEnvelope, "description": "Invalid Request identifier"},
        },
    )
    if include_internal:
        add_capability_route(
            router,
            "/{request_id}/result",
            record_result,
            capability="requests.record_result",
            methods=["POST"],
            response_model=RequestView,
            responses={
                404: {
                    "model": ErrorEnvelope,
                    "description": "Request or definition version not found",
                },
                409: {
                    "model": ErrorEnvelope,
                    "description": "Lifecycle, result, revision or idempotency conflict",
                },
                422: {"model": ErrorEnvelope, "description": "Invalid input or result payload"},
                500: {
                    "model": ErrorEnvelope,
                    "description": "Result schema invalid; operator intervention required",
                },
            },
        )
        add_capability_route(
            router,
            "/{request_id}/complete",
            complete,
            capability="requests.complete",
            methods=["POST"],
            response_model=RequestView,
            responses={
                404: {
                    "model": ErrorEnvelope,
                    "description": "Request or definition version not found",
                },
                409: {
                    "model": ErrorEnvelope,
                    "description": "Lifecycle, result, revision or idempotency conflict",
                },
                422: {"model": ErrorEnvelope, "description": "Invalid input or result payload"},
                500: {
                    "model": ErrorEnvelope,
                    "description": "Result schema invalid; operator intervention required",
                },
            },
        )
    add_capability_route(
        router,
        "/{request_id}/cancel",
        cancel,
        capability="requests.cancel",
        methods=["POST"],
        response_model=RequestView,
        responses={
            404: {"model": ErrorEnvelope, "description": "Request not found"},
            409: {
                "model": ErrorEnvelope,
                "description": "Lifecycle, revision or idempotency conflict",
            },
            422: {"model": ErrorEnvelope, "description": "Invalid input"},
        },
    )
    if include_internal:
        add_capability_route(
            router,
            "/{request_id}/fail",
            fail,
            capability="requests.fail",
            methods=["POST"],
            response_model=RequestView,
            responses={
                404: {"model": ErrorEnvelope, "description": "Request not found"},
                409: {
                    "model": ErrorEnvelope,
                    "description": "Lifecycle, revision or idempotency conflict",
                },
                422: {"model": ErrorEnvelope, "description": "Invalid input"},
            },
        )
    return router
