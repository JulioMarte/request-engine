from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, status

from request_engine.modules.queue.api.holder_waitlist_routes import add_holder_waitlist_routes
from request_engine.modules.queue.api.models import (
    AcceptedSlotOfferView,
    JoinQueueBody,
    JoinWaitlistBody,
    LeaveQueueBody,
    LeaveWaitlistBody,
    QueueEntryView,
    QueueStatusView,
    ResolveSlotOfferBody,
    ServiceQueueView,
    SlotOfferView,
    WaitlistEntryView,
)
from request_engine.modules.queue.api.turn_routes import add_turn_routes
from request_engine.modules.queue.application.authority import WAITLIST_SUBJECT_OVERRIDE_PERMISSION
from request_engine.modules.queue.application.commands.accept_slot_offer import (
    AcceptSlotOfferCommand,
    AcceptSlotOfferExecutor,
    accept_slot_offer,
)
from request_engine.modules.queue.application.commands.arrive_turn import ArriveTurnExecutor
from request_engine.modules.queue.application.commands.call_next import (
    CallNextCommand,
    CallNextExecutor,
    call_next,
)
from request_engine.modules.queue.application.commands.configure_turn_policy import (
    TurnPolicyExecutor,
)
from request_engine.modules.queue.application.commands.decline_slot_offer import (
    DeclineSlotOfferCommand,
    DeclineSlotOfferExecutor,
    decline_slot_offer,
)
from request_engine.modules.queue.application.commands.join_queue import (
    JoinQueueCommand,
    JoinQueueExecutor,
    join_queue,
)
from request_engine.modules.queue.application.commands.join_waitlist import (
    JoinWaitlistCommand,
    JoinWaitlistExecutor,
    join_waitlist,
)
from request_engine.modules.queue.application.commands.leave_queue import (
    LeaveQueueCommand,
    LeaveQueueExecutor,
    leave_queue,
)
from request_engine.modules.queue.application.commands.leave_waitlist import (
    LeaveWaitlistCommand,
    LeaveWaitlistExecutor,
    leave_waitlist,
)
from request_engine.modules.queue.application.errors import WaitlistEntryNotFound
from request_engine.modules.queue.application.queries.get_queue_status import (
    QueueStatusReader,
    get_queue_status,
)
from request_engine.modules.queue.application.queries.get_waitlist_entry import (
    WaitlistEntryReader,
    get_waitlist_entry,
)
from request_engine.modules.queue.application.queries.holder_waitlist import HolderWaitlistReader
from request_engine.modules.queue.application.queries.list_service_queues import (
    ServiceQueueCatalogReader,
    list_service_queues,
)
from request_engine.modules.queue.application.queries.turn_tickets import TurnTicketReader
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext, PrincipalKind
from request_engine.platform.security.http import ActorResolver, require_capability
from request_engine.platform.security.inbound_contact import (
    InboundContactHeader,
    admit_inbound_contact,
)

IdempotencyKey = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, max_length=250),
]

SUBJECT_OVERRIDE_PERMISSION = "queue.subject_override"


def create_router(
    *,
    join_executor: JoinQueueExecutor,
    call_next_executor: CallNextExecutor,
    leave_executor: LeaveQueueExecutor,
    reader: QueueStatusReader,
    catalog_reader: ServiceQueueCatalogReader,
    waitlist_join_executor: JoinWaitlistExecutor,
    waitlist_leave_executor: LeaveWaitlistExecutor,
    waitlist_reader: WaitlistEntryReader,
    actor_resolver: ActorResolver,
    slot_offer_accept_executor: AcceptSlotOfferExecutor | None = None,
    slot_offer_decline_executor: DeclineSlotOfferExecutor | None = None,
    holder_waitlist_reader: HolderWaitlistReader | None = None,
    ticket_reader: TurnTicketReader | None = None,
    arrival_executor: ArriveTurnExecutor | None = None,
    policy_executor: TurnPolicyExecutor | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/v1", tags=["queues"])

    async def authenticated_actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def queues(
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
    ) -> tuple[ServiceQueueView, ...]:
        require_capability(actor, "queue.list")
        result = await list_service_queues(
            catalog_reader,
            organization_id=actor.organization_id,
            active_only=True,
        )
        return tuple(ServiceQueueView.from_contract(item) for item in result)

    async def join(
        queue_id: UUID,
        body: JoinQueueBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> QueueEntryView:
        require_capability(actor, "queue.join")
        if body.priority is not None:
            require_capability(actor, "queue.set_priority")
        sender = admit_inbound_contact(inbound_contact, actor)
        override = actor.allows(SUBJECT_OVERRIDE_PERMISSION)
        entry = await join_queue(
            join_executor,
            JoinQueueCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                queue_id=queue_id,
                subject_party_id=body.subject_party_id,
                reservation_id=body.reservation_id,
                offering_id=body.offering_id,
                idempotency_key=idempotency_key,
                allow_subject_override=override,
                presence=body.presence,
                service_date=body.service_date,
                queue_session_id=body.queue_session_id,
                arrival_lead_minutes=body.arrival_lead_minutes,
                joined_via=(
                    "agent"
                    if actor.principal_kind is PrincipalKind.AGENT
                    else "staff"
                    if override
                    else "self"
                ),
                inbound_contact=sender,
                priority=body.priority,
                priority_reason=body.priority_reason,
            ),
        )
        return QueueEntryView.from_contract(entry)

    async def queue_status(
        queue_id: UUID,
        subject_party_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
    ) -> QueueStatusView:
        require_capability(actor, "queue.status")
        result = await get_queue_status(
            reader,
            organization_id=actor.organization_id,
            principal_id=actor.principal_id,
            queue_id=queue_id,
            subject_party_id=subject_party_id,
            allow_subject_override=actor.allows(SUBJECT_OVERRIDE_PERMISSION),
        )
        return QueueStatusView.from_contract(result)

    async def leave(
        queue_id: UUID,
        queue_entry_id: UUID,
        body: LeaveQueueBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> QueueEntryView:
        require_capability(actor, "queue.leave")
        sender = admit_inbound_contact(inbound_contact, actor)
        entry = await leave_queue(
            leave_executor,
            LeaveQueueCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                queue_id=queue_id,
                queue_entry_id=queue_entry_id,
                expected_revision=body.expected_revision,
                reason=body.reason,
                idempotency_key=idempotency_key,
                allow_subject_override=actor.allows(SUBJECT_OVERRIDE_PERMISSION),
                inbound_contact=sender,
            ),
        )
        return QueueEntryView.from_contract(entry)

    async def call_next_entry(
        queue_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> QueueEntryView | None:
        require_capability(actor, "queue.call_next")
        entry = await call_next(
            call_next_executor,
            CallNextCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                queue_id=queue_id,
                idempotency_key=idempotency_key,
            ),
        )
        return QueueEntryView.from_contract(entry) if entry is not None else None

    async def join_waitlist_entry(
        body: JoinWaitlistBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> WaitlistEntryView:
        require_capability(actor, "waitlist.join")
        sender = admit_inbound_contact(inbound_contact, actor)
        entry = await join_waitlist(
            waitlist_join_executor,
            JoinWaitlistCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                offering_id=body.offering_id,
                subject_party_id=body.subject_party_id,
                location_id=body.location_id,
                preferred_resource_id=body.preferred_resource_id,
                earliest_start=body.earliest_start,
                latest_start=body.latest_start,
                idempotency_key=idempotency_key,
                allow_subject_override=actor.allows(WAITLIST_SUBJECT_OVERRIDE_PERMISSION),
                inbound_contact=sender,
            ),
        )
        return WaitlistEntryView.from_contract(entry)

    async def waitlist_entry_status(
        waitlist_entry_id: UUID,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
    ) -> WaitlistEntryView:
        require_capability(actor, "waitlist.read")
        entry = await get_waitlist_entry(
            waitlist_reader,
            organization_id=actor.organization_id,
            principal_id=actor.principal_id,
            waitlist_entry_id=waitlist_entry_id,
            allow_subject_override=actor.allows(WAITLIST_SUBJECT_OVERRIDE_PERMISSION),
        )
        if entry is None:
            raise WaitlistEntryNotFound(waitlist_entry_id)
        return WaitlistEntryView.from_contract(entry)

    async def leave_waitlist_entry(
        waitlist_entry_id: UUID,
        body: LeaveWaitlistBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        inbound_contact: InboundContactHeader = None,
    ) -> WaitlistEntryView:
        require_capability(actor, "waitlist.leave")
        sender = admit_inbound_contact(inbound_contact, actor)
        entry = await leave_waitlist(
            waitlist_leave_executor,
            LeaveWaitlistCommand(
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                waitlist_entry_id=waitlist_entry_id,
                expected_revision=body.expected_revision,
                reason=body.reason,
                idempotency_key=idempotency_key,
                allow_subject_override=actor.allows(WAITLIST_SUBJECT_OVERRIDE_PERMISSION),
                inbound_contact=sender,
            ),
        )
        return WaitlistEntryView.from_contract(entry)

    add_capability_route(
        router,
        "/queues",
        queues,
        capability="queue.list",
        methods=["GET"],
        operation_id="queue_list",
        tool_name="queue_list",
        tool_audiences=("operator",),
        summary="List service queues",
        description=("List this business's service queues."),
        response_model=tuple[ServiceQueueView, ...],
    )
    add_capability_route(
        router,
        "/queues/{queue_id}/join",
        join,
        capability="queue.join",
        methods=["POST"],
        operation_id="queue_join",
        summary="Take a turn in a service queue",
        description=(
            "presence=remote issues a turn from outside (WhatsApp): it respects the queue's "
            "intake stop, opening time, daily cap, walk-in reserve and turns per number, "
            "and is called only after queue_ticket_arrive. With X-RE-Inbound-Contact the "
            "subject must be the sender's own Party. With reservation_id the appointment "
            "must be on the turn's day (409 reservation_not_today otherwise). Returns the "
            "readable ticket_number."
        ),
        response_model=QueueEntryView,
        status_code=status.HTTP_201_CREATED,
    )
    add_capability_route(
        router,
        "/queues/{queue_id}/status",
        queue_status,
        capability="queue.status",
        methods=["GET"],
        operation_id="queue_status",
        tool_name="queue_status",
        tool_audiences=("operator",),
        summary="Get queue status",
        description=("Read the current waiting status of one service queue."),
        response_model=QueueStatusView,
    )
    add_capability_route(
        router,
        "/queues/{queue_id}/entries/{queue_entry_id}/leave",
        leave,
        capability="queue.leave",
        methods=["POST"],
        operation_id="queue_leave",
        summary="Give up a turn («ya no voy»)",
        description=(
            "Cancels a waiting or called turn by identity and expected_revision. The number "
            "is not reused and nobody is renumbered."
        ),
        response_model=QueueEntryView,
    )
    add_capability_route(
        router,
        "/queues/{queue_id}/call-next",
        call_next_entry,
        capability="queue.call_next",
        methods=["POST"],
        response_model=QueueEntryView | None,
    )
    add_capability_route(
        router,
        "/waitlist",
        join_waitlist_entry,
        capability="waitlist.join",
        methods=["POST"],
        operation_id="waitlist_join",
        response_model=WaitlistEntryView,
        status_code=status.HTTP_201_CREATED,
    )
    if ticket_reader is not None and arrival_executor is not None and policy_executor is not None:
        add_turn_routes(
            router,
            tickets=ticket_reader,
            arrival=arrival_executor,
            policies=policy_executor,
            authenticated_actor=authenticated_actor,
        )
    if holder_waitlist_reader is not None:
        # Before "/waitlist/{waitlist_entry_id}" so "mine" is never parsed as an id.
        add_holder_waitlist_routes(
            router, reader=holder_waitlist_reader, authenticated_actor=authenticated_actor
        )
    add_capability_route(
        router,
        "/waitlist/{waitlist_entry_id}",
        waitlist_entry_status,
        capability="waitlist.read",
        methods=["GET"],
        response_model=WaitlistEntryView,
    )
    add_capability_route(
        router,
        "/waitlist/{waitlist_entry_id}/leave",
        leave_waitlist_entry,
        capability="waitlist.leave",
        methods=["POST"],
        operation_id="waitlist_leave",
        response_model=WaitlistEntryView,
    )

    if slot_offer_accept_executor is not None and slot_offer_decline_executor is not None:
        accept_executor = slot_offer_accept_executor
        decline_executor = slot_offer_decline_executor

        async def accept_offer(
            slot_offer_id: UUID,
            body: ResolveSlotOfferBody,
            actor: Annotated[ActorContext, Depends(authenticated_actor)],
            idempotency_key: IdempotencyKey,
            inbound_contact: InboundContactHeader = None,
        ) -> AcceptedSlotOfferView:
            require_capability(actor, "waitlist.accept_offer")
            sender = admit_inbound_contact(inbound_contact, actor)
            accepted = await accept_slot_offer(
                accept_executor,
                AcceptSlotOfferCommand(
                    organization_id=actor.organization_id,
                    principal_id=actor.principal_id,
                    slot_offer_id=slot_offer_id,
                    expected_revision=body.expected_revision,
                    idempotency_key=idempotency_key,
                    allow_subject_override=actor.allows(WAITLIST_SUBJECT_OVERRIDE_PERMISSION),
                    inbound_contact=sender,
                ),
            )
            return AcceptedSlotOfferView.from_contract(accepted)

        async def decline_offer(
            slot_offer_id: UUID,
            body: ResolveSlotOfferBody,
            actor: Annotated[ActorContext, Depends(authenticated_actor)],
            idempotency_key: IdempotencyKey,
            inbound_contact: InboundContactHeader = None,
        ) -> SlotOfferView:
            require_capability(actor, "waitlist.decline_offer")
            sender = admit_inbound_contact(inbound_contact, actor)
            resolution = await decline_slot_offer(
                decline_executor,
                DeclineSlotOfferCommand(
                    organization_id=actor.organization_id,
                    principal_id=actor.principal_id,
                    slot_offer_id=slot_offer_id,
                    expected_revision=body.expected_revision,
                    idempotency_key=idempotency_key,
                    allow_subject_override=actor.allows(WAITLIST_SUBJECT_OVERRIDE_PERMISSION),
                    inbound_contact=sender,
                ),
            )
            return SlotOfferView.from_contract(resolution.offer)

        add_capability_route(
            router,
            "/waitlist/offers/{slot_offer_id}/accept",
            accept_offer,
            capability="waitlist.accept_offer",
            methods=["POST"],
            operation_id="waitlist_accept_offer",
            response_model=AcceptedSlotOfferView,
        )
        add_capability_route(
            router,
            "/waitlist/offers/{slot_offer_id}/decline",
            decline_offer,
            capability="waitlist.decline_offer",
            methods=["POST"],
            operation_id="waitlist_decline_offer",
            response_model=SlotOfferView,
        )

    return router
