"""Receivables HTTP operations (design cobros §5).

| operationId | method/path | capability |
|---|---|---|
| receivables_upsert | PUT /v1/receivables/{external_ref} | receivables.ingest |
| receivables_list | GET /v1/receivables | receivables.read |
| receivables_read | GET /v1/receivables/{receivable_id} | receivables.read |
| receivables_list_mine | GET /v1/receivables/mine (X-RE-Inbound-Contact) | receivables.read_own |
| receivables_mark_paid | POST /v1/receivables/{receivable_id}/mark-paid | receivables.manage |
| receivables_cancel | POST /v1/receivables/{receivable_id}/cancel | receivables.manage |
| receivables_reminder_opt_out_set | PUT .../reminder-opt-outs/{party_id} | receivables.manage |
| receivables_reminder_policy_read | GET /v1/receivables/reminder-policy | receivables.read |
| receivables_reminder_policy_replace | PUT .../reminder-policy | receivables.configure |
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status

from request_engine.modules.receivables.api.models import (
    OwnReceivableView,
    ReceivablePageView,
    ReceivableView,
    ReminderOptOutBody,
    ReminderOptOutView,
    ReminderPolicyBody,
    ReminderPolicyView,
    SettleReceivableBody,
    UpsertReceivableBody,
)
from request_engine.modules.receivables.application.commands import (
    CustomerReference,
    ReceivableCommands,
    ReceivableListQuery,
    ReceivableReader,
    ReplaceReminderPolicyCommand,
    SetReminderOptOutCommand,
    SettleReceivableCommand,
    UpsertReceivableCommand,
)
from request_engine.modules.receivables.domain.reminders import ReceivableStatus
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.http.errors import ErrorEnvelope
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    admit_inbound_contact,
)

_ERRORS = {
    403: {"model": ErrorEnvelope, "description": "Capability missing"},
    404: {"model": ErrorEnvelope, "description": "Not found in this organization"},
    409: {"model": ErrorEnvelope, "description": "Revision or state conflict"},
    422: {"model": ErrorEnvelope, "description": "Invalid value or payment link"},
}
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=250)]


def add_receivable_routes(  # noqa: C901 - one cohesive route table
    router: APIRouter,
    *,
    commands: ReceivableCommands,
    reader: ReceivableReader,
    authenticated_actor: Callable[[Request], Awaitable[ActorContext]],
) -> None:
    async def upsert(
        external_ref: str,
        body: UpsertReceivableBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
        idempotency_key: IdempotencyKey,
    ) -> ReceivableView:
        require_capability(actor, "receivables.ingest")
        result = await commands.upsert(
            actor,
            UpsertReceivableCommand(
                external_ref=external_ref,
                customer=CustomerReference(
                    party_id=body.customer.party_id,
                    cedula=body.customer.cedula,
                    phone=body.customer.phone,
                    email=body.customer.email,
                ),
                amount=body.amount,
                currency=body.currency,
                concept=body.concept,
                due_date=body.due_date,
                status=ReceivableStatus(body.status),
                payment_url=body.payment_url,
                idempotency_key=idempotency_key,
            ),
        )
        response.status_code = status.HTTP_201_CREATED if result.created else status.HTTP_200_OK
        response.headers["X-RE-Receivable-Changed"] = "true" if result.changed else "false"
        return ReceivableView.from_contract(result.receivable)

    async def list_receivables(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        status_filter: Annotated[
            Literal["pending", "paid", "cancelled"] | None, Query(alias="status")
        ] = None,
        party_id: UUID | None = None,
        unresolved: bool = False,
        due_from: date | None = None,
        due_to: date | None = None,
        after: UUID | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ) -> ReceivablePageView:
        require_capability(actor, "receivables.read")
        page = await reader.list_receivables(
            actor,
            ReceivableListQuery(
                status=None if status_filter is None else ReceivableStatus(status_filter),
                party_id=party_id,
                unresolved_only=unresolved,
                due_from=due_from,
                due_to=due_to,
                limit=limit,
                after=after,
            ),
        )
        return ReceivablePageView(
            items=tuple(ReceivableView.from_contract(item) for item in page.items),
            next_after=page.next_after,
        )

    async def list_mine(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        response: Response,
        inbound_contact: InboundContactHeader = None,
        limit: Annotated[int, Query(ge=1, le=20)] = 10,
    ) -> tuple[OwnReceivableView, ...]:
        require_capability(actor, "receivables.read_own")
        sender = admit_inbound_contact(inbound_contact, actor)
        if sender is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="inbound_contact_required: send X-RE-Inbound-Contact for the sender",
            )
        items = await reader.list_mine(actor, sender, limit)
        response.headers["Cache-Control"] = "no-store"
        today = datetime.now(UTC).date()
        return tuple(OwnReceivableView.from_contract(item, today) for item in items)

    async def read_receivable(
        receivable_id: UUID, actor: Annotated[ActorContext, Depends(authenticated_actor)]
    ) -> ReceivableView:
        require_capability(actor, "receivables.read")
        return ReceivableView.from_contract(await reader.read_receivable(actor, receivable_id))

    def settle_endpoint(target: ReceivableStatus) -> Callable[..., Awaitable[ReceivableView]]:
        async def settle(
            receivable_id: UUID,
            body: SettleReceivableBody,
            actor: Annotated[ActorContext, Depends(authenticated_actor)],
            idempotency_key: IdempotencyKey,
        ) -> ReceivableView:
            require_capability(actor, "receivables.manage")
            receivable = await commands.settle(
                actor,
                SettleReceivableCommand(
                    receivable_id=receivable_id,
                    target_status=target,
                    expected_revision=body.expected_revision,
                    idempotency_key=idempotency_key,
                    note=body.note,
                ),
            )
            return ReceivableView.from_contract(receivable)

        return settle

    async def set_opt_out(
        party_id: UUID,
        body: ReminderOptOutBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> ReminderOptOutView:
        require_capability(actor, "receivables.manage")
        opted_out = await commands.set_opt_out(
            actor,
            SetReminderOptOutCommand(
                party_id=party_id, opted_out=body.opted_out, idempotency_key=idempotency_key
            ),
        )
        return ReminderOptOutView(party_id=party_id, opted_out=opted_out)

    async def read_policy(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
    ) -> ReminderPolicyView:
        require_capability(actor, "receivables.read")
        return ReminderPolicyView.from_contract(await reader.read_policy(actor))

    async def replace_policy(
        body: ReminderPolicyBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> ReminderPolicyView:
        require_capability(actor, "receivables.configure")
        state = await commands.replace_policy(
            actor,
            ReplaceReminderPolicyCommand(
                enabled=body.enabled,
                days_before=body.days_before,
                on_due_date=body.on_due_date,
                overdue_every_days=body.overdue_every_days,
                overdue_max=body.overdue_max,
                send_local_time=body.send_local_time,
                timezone=body.timezone,
                allowed_payment_domains=tuple(body.allowed_payment_domains),
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
            ),
        )
        return ReminderPolicyView.from_contract(state)

    # Literal paths before the parameterized ones.
    add_capability_route(
        router,
        "/mine",
        list_mine,
        capability="receivables.read_own",
        methods=["GET"],
        operation_id="receivables_list_mine",
        summary="Pending amounts of the attested sender",
        description=(
            "Requires X-RE-Inbound-Contact. Pending receivables of the Parties the sender "
            "currently is (possession-verified own contact point), earliest due first. "
            "Representations do not open another person's receivables."
        ),
        response_model=tuple[OwnReceivableView, ...],
        responses={400: {"model": ErrorEnvelope, "description": "Sender attestation missing"}},
    )
    add_capability_route(
        router,
        "/reminder-policy",
        read_policy,
        capability="receivables.read",
        methods=["GET"],
        operation_id="receivables_reminder_policy_read",
        summary="The business's payment reminder policy (defaults when never set)",
        response_model=ReminderPolicyView,
    )
    add_capability_route(
        router,
        "/reminder-policy",
        replace_policy,
        capability="receivables.configure",
        methods=["PUT"],
        operation_id="receivables_reminder_policy_replace",
        summary="Replace the payment reminder policy and authorized payment domains",
        description=(
            "Optimistic: expected_revision 0 creates it. Applies to receivables ingested or "
            "changed afterwards; disabling stops every reminder not yet sent."
        ),
        response_model=ReminderPolicyView,
        responses=_ERRORS,
    )
    add_capability_route(
        router,
        "/reminder-opt-outs/{party_id}",
        set_opt_out,
        capability="receivables.manage",
        methods=["PUT"],
        operation_id="receivables_reminder_opt_out_set",
        summary="Record that a patient does (not) want payment reminders",
        response_model=ReminderOptOutView,
        responses=_ERRORS,
    )
    add_capability_route(
        router,
        "",
        list_receivables,
        capability="receivables.read",
        methods=["GET"],
        operation_id="receivables_list",
        summary="Who owes what (filters: status, party, unresolved, due range)",
        response_model=ReceivablePageView,
    )
    add_capability_route(
        router,
        "/{receivable_id}/mark-paid",
        settle_endpoint(ReceivableStatus.PAID),
        capability="receivables.manage",
        methods=["POST"],
        operation_id="receivables_mark_paid",
        summary="Staff record that a receivable was paid; pending reminders stop",
        response_model=ReceivableView,
        responses=_ERRORS,
    )
    add_capability_route(
        router,
        "/{receivable_id}/cancel",
        settle_endpoint(ReceivableStatus.CANCELLED),
        capability="receivables.manage",
        methods=["POST"],
        operation_id="receivables_cancel",
        summary="Staff cancel a receivable; pending reminders stop",
        response_model=ReceivableView,
        responses=_ERRORS,
    )
    add_capability_route(
        router,
        "/{receivable_id}",
        read_receivable,
        capability="receivables.read",
        methods=["GET"],
        operation_id="receivables_read",
        summary="One receivable with its planned reminders",
        response_model=ReceivableView,
        responses=_ERRORS,
    )
    add_capability_route(
        router,
        "/{external_ref}",
        upsert,
        capability="receivables.ingest",
        methods=["PUT"],
        operation_id="receivables_upsert",
        summary="Create or update a receivable by the billing system's reference",
        description=(
            "Requires Idempotency-Key (a reused key with another body is a conflict). "
            "Naturally idempotent by (organization, external_ref): the same body again "
            "changes nothing "
            "(200, X-RE-Receivable-Changed: false); a different body updates it and re-plans "
            "its reminders (200); a new reference creates it (201). The customer resolves "
            "only to an existing Party (party_id, then cédula, phone, email; exactly one "
            "match), otherwise it is stored as unresolved and never reminded. paid/cancelled "
            "stop every reminder not yet sent. payment_url must be https on an authorized "
            "domain (422 payment_url_not_allowed)."
        ),
        response_model=ReceivableView,
        responses=_ERRORS,
    )
