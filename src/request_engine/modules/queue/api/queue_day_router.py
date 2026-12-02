"""A queue's days: sessions (tandas), delays, desk turns, availability, metrics (ADR 0030).

* ``queue_sessions_list`` - GET /v1/queues/{id}/sessions (``queue.read_configuration``)
* ``queue_session_create`` - POST /v1/queues/{id}/sessions (``queue.configure_sessions``)
* ``queue_session_update`` - PUT /v1/queues/{id}/sessions/{sid} (``queue.configure_sessions``)
* ``queue_session_deactivate`` - POST /v1/queues/{id}/sessions/{sid}/deactivate
  (``queue.configure_sessions``)
* ``queue_session_delay_report`` - POST /v1/queues/{id}/delays (``queue.report_delay``)
* ``queue_turn_issue`` - POST /v1/queues/{id}/turns (``queue.issue_turn``)
* ``queue_turn_availability`` - GET /v1/queues/{id}/turn-availability (``queue.list``)
* ``queue_metrics_read`` - GET /v1/queues/{id}/metrics (``queue.read_metrics``)

Every command takes ``Idempotency-Key``. Every capability has an agent risk class: the
assistant does what the secretary does when the owner hands it on (owner rule
2026-11-10); the grant, not this router, decides.
"""

from datetime import date, datetime, time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.queue.api.models import QueueEntryView
from request_engine.modules.queue.api.triage_http_support import IdempotencyKey
from request_engine.modules.queue.application.commands.configure_sessions import (
    CreateSessionCommand,
    DelayExecutor,
    IssueTurnCommand,
    IssueTurnExecutor,
    RemoveSessionCommand,
    ReportDelayCommand,
    ReportedDelay,
    SessionDefinition,
    SessionExecutor,
    UpdateSessionCommand,
)
from request_engine.modules.queue.application.queries.turn_days import (
    DayAvailability,
    QueueAvailability,
    QueueMetrics,
    QueueMetricsReader,
    SessionAvailability,
    SessionDayMetrics,
    TurnAvailabilityReader,
)
from request_engine.modules.queue.domain.turn_sessions import QueueSession
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver, require_capability

Weekday = Annotated[int, Field(ge=1, le=7)]


class SessionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str = Field(min_length=1, max_length=60, description="«Mañana», «Tarde».")
    iso_weekdays: list[Weekday] = Field(
        min_length=1, max_length=7, description="ISO weekdays: 1 = Monday … 7 = Sunday."
    )
    starts_at: time = Field(description="Local start; numbering of the session starts here.")
    ends_at: time | None = Field(
        default=None, description="Local end; null = until the next session or the day ends."
    )
    turn_cap: int | None = Field(
        default=None, ge=1, le=1000, description="Turns per session and day; null = no cap."
    )
    remote_opens_at: time | None = Field(
        default=None,
        description=(
            "Local time from which remote turns for TODAY's session are given; null = the "
            "policy's remote_open_at, else the clinic's opening."
        ),
    )

    def definition(self) -> SessionDefinition:
        return SessionDefinition(
            display_name=self.display_name,
            iso_weekdays=tuple(self.iso_weekdays),
            starts_at=self.starts_at,
            ends_at=self.ends_at,
            turn_cap=self.turn_cap,
            remote_opens_at=self.remote_opens_at,
        )


class UpdateSessionBody(SessionBody):
    expected_revision: int = Field(gt=0)


class DeactivateSessionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(gt=0)


class QueueSessionView(BaseModel):
    queue_session_id: UUID
    queue_id: UUID
    display_name: str
    iso_weekdays: list[int]
    starts_at: time
    ends_at: time | None
    turn_cap: int | None
    remote_opens_at: time | None
    active: bool
    revision: int = Field(description="expected_revision for update / deactivate.")

    @classmethod
    def from_domain(cls, item: QueueSession) -> "QueueSessionView":
        return cls(
            queue_session_id=item.id,
            queue_id=item.queue_id,
            display_name=item.display_name,
            iso_weekdays=list(item.iso_weekdays),
            starts_at=item.starts_at,
            ends_at=item.ends_at,
            turn_cap=item.turn_cap,
            remote_opens_at=item.remote_opens_at,
            active=item.active,
            revision=item.revision,
        )


class ReportDelayBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_date: date = Field(description="Day of the late start (today or later).")
    queue_session_id: UUID | None = Field(
        default=None, description="Session that starts late; null = the whole day."
    )
    starts_at_local: time = Field(description="New local start: «empieza a las 10:00».")
    reason: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="Staff-only note; never sent to patients.",
    )


class QueueDelayView(BaseModel):
    delay_id: UUID
    queue_id: UUID
    queue_session_id: UUID | None
    service_date: date
    planned_start_at: datetime | None
    starts_at: datetime
    reason: str | None
    affected_turns: int = Field(description="Waiting turns of that day and session (told).")
    created_at: datetime

    @classmethod
    def from_contract(cls, item: ReportedDelay) -> "QueueDelayView":
        return cls(
            delay_id=item.delay_id,
            queue_id=item.queue_id,
            queue_session_id=item.queue_session_id,
            service_date=item.service_date,
            planned_start_at=item.planned_start_at,
            starts_at=item.starts_at,
            reason=item.reason,
            affected_turns=item.affected_turns,
            created_at=item.created_at,
        )


class IssueTurnBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject_party_id: UUID = Field(description="The patient (an active Party).")
    presence: Literal["remote", "on_site"] = Field(
        default="remote",
        description="remote: by phone (today or a later day); on_site: in the room (today).",
    )
    service_date: date | None = Field(default=None, description="Omit for today.")
    queue_session_id: UUID | None = Field(
        default=None,
        description="Required on a later day with several sessions (422 lists them).",
    )
    priority: Literal["urgent", "preferential", "visitor"] | None = Field(
        default=None, description="Optional priority kind; requires queue.set_priority."
    )
    priority_reason: str | None = Field(default=None, min_length=1, max_length=250)


class SessionAvailabilityView(BaseModel):
    queue_session_id: UUID | None = Field(description="null: the queue has no sessions.")
    display_name: str | None
    starts_at: time | None
    ends_at: time | None
    turn_cap: int | None
    remote_cap: int | None = Field(description="Cap minus the walk-in reserve.")
    turns_given: int
    remote_turns_given: int
    places_left: int | None = Field(description="null = no cap.")
    remote_places_left: int | None = Field(description="null = no cap.")
    remote_opens_at: time | None
    planned_start_at: datetime | None
    reported_start_at: datetime | None = Field(description="Set when a later start is reported.")

    @classmethod
    def from_query(cls, item: SessionAvailability) -> "SessionAvailabilityView":
        return cls(
            queue_session_id=item.queue_session_id,
            display_name=item.display_name,
            starts_at=item.starts_at,
            ends_at=item.ends_at,
            turn_cap=item.turn_cap,
            remote_cap=item.remote_cap,
            turns_given=item.turns_given,
            remote_turns_given=item.remote_turns_given,
            places_left=item.places_left,
            remote_places_left=item.remote_places_left,
            remote_opens_at=item.remote_opens_at,
            planned_start_at=item.planned_start_at,
            reported_start_at=item.reported_start_at,
        )


class DayAvailabilityView(BaseModel):
    service_date: date
    open: bool
    closed_reason: (
        Literal["no_session", "no_hours", "location_closed", "resource_unavailable"] | None
    )
    remote_turns: bool = Field(
        description="A remote turn can be asked for this day (places allowing)."
    )
    remote_refusal: str | None = Field(
        description=(
            "Why not: day_closed, remote_turns_disabled, future_day_not_supported, "
            "beyond_advance_days, session_closed_for_today."
        )
    )
    sessions: list[SessionAvailabilityView]

    @classmethod
    def from_query(cls, item: DayAvailability) -> "DayAvailabilityView":
        return cls(
            service_date=item.service_date,
            open=item.open,
            closed_reason=item.closed_reason,  # type: ignore[arg-type]
            remote_turns=item.remote_turns,
            remote_refusal=item.remote_refusal,
            sessions=[SessionAvailabilityView.from_query(entry) for entry in item.sessions],
        )


class QueueAvailabilityView(BaseModel):
    queue_id: UUID
    today: date
    advance_days: int
    remote_tickets: bool
    days: list[DayAvailabilityView]

    @classmethod
    def from_query(cls, item: QueueAvailability) -> "QueueAvailabilityView":
        return cls(
            queue_id=item.queue_id,
            today=item.today,
            advance_days=item.advance_days,
            remote_tickets=item.remote_tickets,
            days=[DayAvailabilityView.from_query(day) for day in item.days],
        )


class SessionDayMetricsView(BaseModel):
    service_date: date
    queue_session_id: UUID | None
    session_display_name: str | None
    turns_given: int
    remote_turns_given: int
    on_site_turns_given: int
    called: int
    served: int = Field(description="Reached the professional (serving or completed).")
    no_show: int
    cancelled: int = Field(description="Left or cancelled (not by a closed day).")
    released: int = Field(description="Released by a closed day.")
    first_call_at: datetime | None
    last_call_at: datetime | None
    pace_minutes_median: float | None = Field(description="Median minutes between calls.")
    pace_samples: int
    refused: int = Field(description="Remote requests for this day refused by a cap or rule.")
    refused_by_reason: dict[str, int]
    visitors_called: int = Field(
        default=0, description="Visitadores médicos called (latest priority visitor)."
    )
    visitor_minutes: float | None = Field(
        default=None,
        description=(
            "Minutes from each visitor's call to the next call (gaps of 1-90 min); null = "
            "none measured."
        ),
    )

    @classmethod
    def from_query(cls, item: SessionDayMetrics) -> "SessionDayMetricsView":
        return cls(
            service_date=item.service_date,
            queue_session_id=item.queue_session_id,
            session_display_name=item.session_display_name,
            turns_given=item.turns_given,
            remote_turns_given=item.remote_turns_given,
            on_site_turns_given=item.on_site_turns_given,
            called=item.called,
            served=item.served,
            no_show=item.no_show,
            cancelled=item.cancelled,
            released=item.released,
            first_call_at=item.first_call_at,
            last_call_at=item.last_call_at,
            pace_minutes_median=item.pace_minutes_median,
            pace_samples=item.pace_samples,
            refused=item.refused,
            refused_by_reason=item.refused_by_reason,
            visitors_called=item.visitors_called,
            visitor_minutes=item.visitor_minutes,
        )


class QueueMetricsView(BaseModel):
    queue_id: UUID
    from_date: date
    to_date: date
    days: list[SessionDayMetricsView]
    refused_future_day: int = Field(
        description="Requests for another day refused (asked within the window)."
    )
    refused_total: int = Field(description="All refused remote requests asked in the window.")

    @classmethod
    def from_query(cls, item: QueueMetrics) -> "QueueMetricsView":
        return cls(
            queue_id=item.queue_id,
            from_date=item.from_date,
            to_date=item.to_date,
            days=[SessionDayMetricsView.from_query(day) for day in item.days],
            refused_future_day=item.refused_future_day,
            refused_total=item.refused_total,
        )


def create_queue_day_router(
    *,
    sessions: SessionExecutor,
    delays: DelayExecutor,
    turns: IssueTurnExecutor,
    availability: TurnAvailabilityReader,
    metrics: QueueMetricsReader,
    actor_resolver: ActorResolver,
) -> APIRouter:
    router = APIRouter(prefix="/v1", tags=["service-queues"])

    async def actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    async def list_sessions(
        queue_id: UUID,
        current: Annotated[ActorContext, Depends(actor)],
        include_inactive: Annotated[bool, Query()] = False,
    ) -> list[QueueSessionView]:
        require_capability(current, "queue.read_configuration")
        items = await sessions.list_sessions(
            current.organization_id, queue_id, include_inactive=include_inactive
        )
        return [QueueSessionView.from_domain(item) for item in items]

    async def create_session(
        queue_id: UUID,
        body: SessionBody,
        current: Annotated[ActorContext, Depends(actor)],
        idempotency_key: IdempotencyKey,
    ) -> QueueSessionView:
        require_capability(current, "queue.configure_sessions")
        created = await sessions.create_session(
            CreateSessionCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                queue_id=queue_id,
                definition=body.definition(),
                idempotency_key=idempotency_key,
            )
        )
        return QueueSessionView.from_domain(created)

    async def update_session(
        queue_id: UUID,
        queue_session_id: UUID,
        body: UpdateSessionBody,
        current: Annotated[ActorContext, Depends(actor)],
        idempotency_key: IdempotencyKey,
    ) -> QueueSessionView:
        require_capability(current, "queue.configure_sessions")
        updated = await sessions.update_session(
            UpdateSessionCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                queue_id=queue_id,
                session_id=queue_session_id,
                definition=body.definition(),
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
            )
        )
        return QueueSessionView.from_domain(updated)

    async def deactivate_session(
        queue_id: UUID,
        queue_session_id: UUID,
        body: DeactivateSessionBody,
        current: Annotated[ActorContext, Depends(actor)],
        idempotency_key: IdempotencyKey,
    ) -> QueueSessionView:
        require_capability(current, "queue.configure_sessions")
        removed = await sessions.remove_session(
            RemoveSessionCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                queue_id=queue_id,
                session_id=queue_session_id,
                expected_revision=body.expected_revision,
                idempotency_key=idempotency_key,
            )
        )
        return QueueSessionView.from_domain(removed)

    async def report_delay(
        queue_id: UUID,
        body: ReportDelayBody,
        current: Annotated[ActorContext, Depends(actor)],
        idempotency_key: IdempotencyKey,
    ) -> QueueDelayView:
        require_capability(current, "queue.report_delay")
        reported = await delays.report_delay(
            ReportDelayCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                queue_id=queue_id,
                service_date=body.service_date,
                queue_session_id=body.queue_session_id,
                starts_at_local=body.starts_at_local,
                reason=body.reason,
                idempotency_key=idempotency_key,
            )
        )
        return QueueDelayView.from_contract(reported)

    async def issue_turn(
        queue_id: UUID,
        body: IssueTurnBody,
        current: Annotated[ActorContext, Depends(actor)],
        idempotency_key: IdempotencyKey,
    ) -> QueueEntryView:
        require_capability(current, "queue.issue_turn")
        if body.priority is not None:
            require_capability(current, "queue.set_priority")
        entry = await turns.issue_turn(
            IssueTurnCommand(
                organization_id=current.organization_id,
                principal_id=current.principal_id,
                queue_id=queue_id,
                subject_party_id=body.subject_party_id,
                presence=body.presence,
                service_date=body.service_date,
                queue_session_id=body.queue_session_id,
                idempotency_key=idempotency_key,
                priority=body.priority,
                priority_reason=body.priority_reason,
            )
        )
        return QueueEntryView.from_contract(entry)

    async def read_availability(
        queue_id: UUID,
        current: Annotated[ActorContext, Depends(actor)],
        response: Response,
        from_date: Annotated[date | None, Query()] = None,
        days: Annotated[int | None, Query(ge=1, le=62)] = None,
    ) -> QueueAvailabilityView:
        require_capability(current, "queue.list")
        response.headers["Cache-Control"] = "no-store"
        result = await availability.availability(current.organization_id, queue_id, from_date, days)
        return QueueAvailabilityView.from_query(result)

    async def read_metrics(
        queue_id: UUID,
        current: Annotated[ActorContext, Depends(actor)],
        from_date: Annotated[date | None, Query()] = None,
        to_date: Annotated[date | None, Query()] = None,
    ) -> QueueMetricsView:
        require_capability(current, "queue.read_metrics")
        result = await metrics.metrics(current.organization_id, queue_id, from_date, to_date)
        return QueueMetricsView.from_query(result)

    add_capability_route(
        router,
        "/queues/{queue_id}/sessions",
        list_sessions,
        capability="queue.read_configuration",
        methods=["GET"],
        operation_id="queue_sessions_list",
        summary="A queue's sessions (tandas)",
        description="Active sessions by start; include_inactive=true adds deactivated ones.",
        response_model=list[QueueSessionView],
    )
    add_capability_route(
        router,
        "/queues/{queue_id}/sessions",
        create_session,
        capability="queue.configure_sessions",
        methods=["POST"],
        operation_id="queue_session_create",
        summary="Create a session (tanda) of a queue",
        description=(
            "Weekdays, local start, optional end, cap and remote opening. Two active "
            "sessions sharing a weekday cannot overlap (409 queue_session_overlap) nor share "
            "a name (409 queue_session_name_taken). Turn numbers restart per session."
        ),
        response_model=QueueSessionView,
        status_code=201,
    )
    add_capability_route(
        router,
        "/queues/{queue_id}/sessions/{queue_session_id}",
        update_session,
        capability="queue.configure_sessions",
        methods=["PUT"],
        operation_id="queue_session_update",
        summary="Replace a session's definition",
        description=(
            "Turns keep their number and session. Dropping a weekday that still has active "
            "turns from today on is refused (409 queue_session_has_active_turns)."
        ),
        response_model=QueueSessionView,
    )
    add_capability_route(
        router,
        "/queues/{queue_id}/sessions/{queue_session_id}/deactivate",
        deactivate_session,
        capability="queue.configure_sessions",
        methods=["POST"],
        operation_id="queue_session_deactivate",
        summary="Deactivate a session (history keeps it)",
        description=(
            "Refused while the session has active turns today or later "
            "(409 queue_session_has_active_turns): move or release them first."
        ),
        response_model=QueueSessionView,
    )
    add_capability_route(
        router,
        "/queues/{queue_id}/delays",
        report_delay,
        capability="queue.report_delay",
        methods=["POST"],
        operation_id="queue_session_delay_report",
        summary="«La doctora empieza a las 10:00»: a session of a day starts later",
        description=(
            "Appends an immutable fact (latest wins). The ranges move and every waiting "
            "turn of that day and session taken before the report gets one "
            "queue_session_delayed notice. Numbers and order do not change."
        ),
        response_model=QueueDelayView,
        status_code=201,
    )
    add_capability_route(
        router,
        "/queues/{queue_id}/turns",
        issue_turn,
        capability="queue.issue_turn",
        methods=["POST"],
        operation_id="queue_turn_issue",
        summary="The desk gives a turn to a patient (by phone or in the room)",
        description=(
            "Same day, session, cap and closed-day rules as a remote queue_join, except the "
            "remote opening time and the per-number cap. 409 queue_turn_not_admissible "
            "with details.reason; 422 queue_session_required lists the day's sessions."
        ),
        response_model=QueueEntryView,
        status_code=201,
    )
    add_capability_route(
        router,
        "/queues/{queue_id}/turn-availability",
        read_availability,
        capability="queue.list",
        methods=["GET"],
        operation_id="queue_turn_availability",
        summary="Days and sessions where a turn can be taken, with places left",
        description=(
            "From from_date (default today) for days (default advance_days + 1, at most "
            "62): open or closed and why, each session's cap, turns given, places left and "
            "any reported later start. Counts only. Advisory: queue_join re-checks it."
        ),
        response_model=QueueAvailabilityView,
    )
    add_capability_route(
        router,
        "/queues/{queue_id}/metrics",
        read_metrics,
        capability="queue.read_metrics",
        methods=["GET"],
        operation_id="queue_metrics_read",
        summary="Per day and session: turns, served, pace, absences, refused requests",
        description=(
            "Window from_date..to_date (default the last 7 days to today, at most 92). "
            "refused_future_day counts requests for another day refused within the window: "
            "the basis for proposing a cap or turns for later days."
        ),
        response_model=QueueMetricsView,
    )
    return router
