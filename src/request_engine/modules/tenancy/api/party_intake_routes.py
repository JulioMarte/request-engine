"""T3 routes: one-time intake link for cédula and insurance.

* ``parties_intake_link_issue`` — the channel adapter, for the attested sender (header).
* ``parties_intake_links_list`` — staff see the link states in the client card (values are
  read with the ordinary Party reads: documents and administrative identifiers).
* ``party_intake_link_read`` / ``party_intake_link_submit`` — public form, served by the app
  through its BFF. No principal: the token in the body is the authority (single use, at most
  72 h, 10 rejected submissions lock it); every unusable token answers the same 404. The
  token never travels in a URL path or query towards the engine.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.tenancy.api.party_registry_dependencies import IdempotencyKey
from request_engine.modules.tenancy.api.party_registry_errors import PartyRegistryInputInvalid
from request_engine.modules.tenancy.application.party_intake import (
    IntakeLinkInvalid,
    IntakeLinkStatus,
    IssueIntakeLinkCommand,
    PartyIntakeHandler,
    submit_intake,
    validate_issue,
)
from request_engine.modules.tenancy.domain.party_intake import (
    DEFAULT_EXPIRY_MINUTES,
    IntakeValueInvalid,
    parse_intake_token,
)
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorBody, ErrorEnvelope, ErrorResolution
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    admit_inbound_contact,
)

ActorDependency = Callable[[Request], Awaitable[ActorContext]]
_ISSUE = "parties.issue_intake_link"
_READ = "parties.lookup"
_NO_STORE = {"Cache-Control": "no-store"}


class IssueIntakeLinkBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fields: tuple[Literal["cedula", "insurance"], ...] = Field(min_length=1, max_length=2)
    expires_in_minutes: int = Field(default=DEFAULT_EXPIRY_MINUTES, ge=15, le=4320)
    reservation_id: UUID | None = None


class IssuedIntakeLinkView(BaseModel):
    intake_link_id: UUID
    token: str | None = Field(
        description="Returned once; null on an idempotent replay (issue a new link)."
    )
    expires_at: datetime
    fields: tuple[str, ...]


class IntakeLinkStatusView(BaseModel):
    intake_link_id: UUID
    fields: tuple[str, ...]
    status: Literal["open", "submitted", "superseded", "locked", "expired"]
    expires_at: datetime
    created_at: datetime
    submitted_at: datetime | None
    outcome: Literal["stored", "needs_review"] | None
    submitted_fields: tuple[str, ...]
    review_reasons: tuple[str, ...]

    @classmethod
    def from_contract(cls, item: IntakeLinkStatus, now: datetime) -> "IntakeLinkStatusView":
        state = item.status
        shown: Literal["open", "submitted", "superseded", "locked", "expired"]
        if state == "open" and item.expires_at <= now:
            shown = "expired"
        elif state in ("open", "submitted", "superseded", "locked"):
            shown = state  # type: ignore[assignment]
        else:
            shown = "locked"
        outcome: Literal["stored", "needs_review"] | None = (
            "stored"
            if item.outcome == "stored"
            else "needs_review"
            if item.outcome == "needs_review"
            else None
        )
        return cls(
            intake_link_id=item.intake_link_id,
            fields=item.fields,
            status=shown,
            expires_at=item.expires_at,
            created_at=item.created_at,
            submitted_at=item.submitted_at,
            outcome=outcome,
            submitted_fields=item.submitted_fields,
            review_reasons=item.review_reasons,
        )


class IntakeLinkListView(BaseModel):
    items: tuple[IntakeLinkStatusView, ...]


class IntakeTokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=40, max_length=160, repr=False)


class IntakeFormView(BaseModel):
    business_display_name: str
    fields: tuple[str, ...]
    expires_at: datetime


class IntakeSubmitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=40, max_length=160, repr=False)
    cedula: str | None = Field(default=None, max_length=32, repr=False)
    insurance_issuer: str | None = Field(default=None, max_length=128, repr=False)
    insurance_member_id: str | None = Field(default=None, max_length=64, repr=False)
    without_insurance: bool = False


class IntakeReceivedView(BaseModel):
    status: Literal["received"] = "received"


def _token(raw: str):  # noqa: ANN202 - local helper
    token = parse_intake_token(raw)
    if token is None:
        raise IntakeLinkInvalid()
    return token


def add_party_intake_error_handlers(app: FastAPI) -> None:
    async def invalid_link(_: Request, exc: Exception) -> JSONResponse:
        del exc
        body = ErrorBody(
            code="intake_link_invalid",
            message="this link is not valid any more",
            resolution=ErrorResolution.CHOOSE_ALTERNATIVE,
        )
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=ErrorEnvelope(error=body).model_dump(mode="json"),
            headers=_NO_STORE,
        )

    async def invalid_value(_: Request, exc: Exception) -> JSONResponse:
        field = exc.field if isinstance(exc, IntakeValueInvalid) else "form"
        body = ErrorBody(
            code="intake_value_invalid",
            message=f"check the field {field}",
            resolution=ErrorResolution.FIX_REQUEST,
            details={"field": field},
        )
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=ErrorEnvelope(error=body).model_dump(mode="json"),
            headers=_NO_STORE,
        )

    app.add_exception_handler(IntakeLinkInvalid, invalid_link)
    app.add_exception_handler(IntakeValueInvalid, invalid_value)


def add_party_intake_routes(
    party_router: APIRouter,
    intake_router: APIRouter,
    *,
    handler: PartyIntakeHandler,
    authenticated_actor: ActorDependency,
) -> None:
    async def issue_route(
        body: IssueIntakeLinkBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        response: Response,
        inbound_contact: InboundContactHeader = None,
    ) -> IssuedIntakeLinkView:
        require_capability(actor, _ISSUE)
        sender = admit_inbound_contact(inbound_contact, actor)
        if sender is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="inbound_contact_required: send X-RE-Inbound-Contact for the sender",
            )
        try:
            command = validate_issue(
                IssueIntakeLinkCommand(
                    organization_id=actor.organization_id,
                    principal_id=actor.principal_id,
                    sender=sender,
                    fields=tuple(body.fields),
                    idempotency_key=idempotency_key,
                    expires_in_minutes=body.expires_in_minutes,
                    reservation_id=body.reservation_id,
                )
            )
            issued = await handler.issue(command)
        except ValueError as error:
            raise PartyRegistryInputInvalid(str(error)) from None
        response.headers.update(_NO_STORE)
        return IssuedIntakeLinkView(
            intake_link_id=issued.intake_link_id,
            token=issued.token,
            expires_at=issued.expires_at,
            fields=issued.fields,
        )

    async def list_route(
        party_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
    ) -> IntakeLinkListView:
        require_capability(actor, _READ)
        response.headers.update(_NO_STORE)
        items = await handler.list_for_party(actor.organization_id, party_id)
        now = datetime.now(tz=items[0].expires_at.tzinfo) if items else datetime.now()
        return IntakeLinkListView(
            items=tuple(IntakeLinkStatusView.from_contract(item, now) for item in items)
        )

    async def read_route(body: IntakeTokenBody, response: Response) -> IntakeFormView:
        form = await handler.read(_token(body.token))
        response.headers.update(_NO_STORE)
        return IntakeFormView(
            business_display_name=form.business_display_name,
            fields=form.fields,
            expires_at=form.expires_at,
        )

    async def submit_route(body: IntakeSubmitBody, response: Response) -> IntakeReceivedView:
        await submit_intake(
            handler,
            _token(body.token),
            cedula=body.cedula.strip() if body.cedula and body.cedula.strip() else None,
            insurance_issuer=body.insurance_issuer,
            insurance_member_id=body.insurance_member_id,
            without_insurance=body.without_insurance,
        )
        response.headers.update(_NO_STORE)
        return IntakeReceivedView()

    add_capability_route(
        intake_router,
        "",
        issue_route,
        capability=_ISSUE,
        methods=["POST"],
        operation_id="parties_intake_link_issue",
        response_model=IssuedIntakeLinkView,
        status_code=status.HTTP_201_CREATED,
        responses={403: {"model": ErrorEnvelope, "description": "holder_contact_required"}},
    )
    add_capability_route(
        party_router,
        "/{party_id}/intake-links",
        list_route,
        capability=_READ,
        methods=["GET"],
        operation_id="parties_intake_links_list",
        response_model=IntakeLinkListView,
    )
    public = {
        "x-request-engine-owner": "tenancy",
        "x-request-engine-authentication": "intake-link-token",
    }
    errors: dict[int | str, dict[str, object]] = {
        404: {"model": ErrorEnvelope, "description": "intake_link_invalid (every reason)"},
        422: {"model": ErrorEnvelope, "description": "intake_value_invalid (details.field)"},
    }
    intake_router.add_api_route(
        ":read",
        read_route,
        methods=["POST"],
        operation_id="party_intake_link_read",
        response_model=IntakeFormView,
        summary="Read the public intake form a one-time link opens",
        description="Public. The token is the authority; it is never echoed or logged.",
        responses=errors,
        openapi_extra={**public, "x-request-engine-kind": "query"},
    )
    intake_router.add_api_route(
        ":submit",
        submit_route,
        methods=["POST"],
        operation_id="party_intake_link_submit",
        response_model=IntakeReceivedView,
        summary="Submit the cédula and insurance of a one-time intake link (single use)",
        description=(
            "Public. Writes the values on the business's Party (subject-attributed); a value "
            "that conflicts with another record is not written and the link records "
            "needs_review for staff. The answer never reveals either case."
        ),
        responses=errors,
        openapi_extra={
            **public,
            "x-request-engine-kind": "command",
            "x-request-engine-idempotency": "single-use-intake-link",
        },
    )
