"""Receivables HTTP surface (design cobros §5)."""

from fastapi import APIRouter, FastAPI, Request

from request_engine.modules.communications.contracts.communication_preferences import (
    CommunicationPreferences,
)
from request_engine.modules.communications.contracts.notification_programs import (
    NotificationScheduler,
)
from request_engine.modules.receivables.adapters.db.receivable_commands import (
    PostgresReceivableCommands,
)
from request_engine.modules.receivables.adapters.db.receivable_plans import (
    PostgresReceivablePlans,
)
from request_engine.modules.receivables.adapters.db.receivable_reader import (
    PostgresReceivableReader,
)
from request_engine.modules.receivables.api.errors import add_receivable_error_handlers
from request_engine.modules.receivables.api.plan_routes import add_plan_routes
from request_engine.modules.receivables.api.routes import add_receivable_routes
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.http import ActorResolver


def install_http(
    app: FastAPI,
    *,
    session_factory: SessionFactory,
    actor_resolver: ActorResolver,
    reminder_scheduler: NotificationScheduler,
    preferences: CommunicationPreferences,
) -> None:
    async def authenticated_actor(request: Request) -> ActorContext:
        return await actor_resolver.resolve_actor(request)

    add_receivable_error_handlers(app)
    router = APIRouter(prefix="/v1/receivables", tags=["receivables"])
    # Plan routes first: their literal "/plans" paths precede "/{receivable_id}".
    add_plan_routes(
        router,
        plans=PostgresReceivablePlans(session_factory, reminder_scheduler, preferences),
        authenticated_actor=authenticated_actor,
    )
    add_receivable_routes(
        router,
        commands=PostgresReceivableCommands(session_factory, reminder_scheduler, preferences),
        reader=PostgresReceivableReader(session_factory, reminder_scheduler),
        authenticated_actor=authenticated_actor,
    )
    app.include_router(router)
