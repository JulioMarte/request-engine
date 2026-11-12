from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from request_engine.platform.db.execution_budget import PostgresExecutionBudget, PostgresPoolBudget
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.discovery_handoff_context import (
    current_discovery_handoff_id,
)
from request_engine.platform.security.execution_context import current_actor_context
from request_engine.platform.security.platform_context import PlatformActorContext

SessionFactory = async_sessionmaker[AsyncSession]


def create_postgres_engine(
    database_url: str,
    *,
    echo: bool = False,
    budget: PostgresExecutionBudget | None = None,
    pool_budget: PostgresPoolBudget | None = None,
) -> AsyncEngine:
    """Create the process-level async PostgreSQL engine."""

    pool_budget = pool_budget or PostgresPoolBudget.from_environment()
    if budget is None:
        return create_async_engine(
            database_url,
            echo=echo,
            pool_pre_ping=True,
            pool_size=pool_budget.size,
            max_overflow=pool_budget.max_overflow,
        )
    driver = make_url(database_url).get_driver_name()
    settings = budget.server_settings()
    if driver == "asyncpg":
        connect_args = {"server_settings": settings}
    elif driver == "psycopg":
        connect_args = {"options": " ".join(f"-c {key}={value}" for key, value in settings.items())}
    else:
        raise ValueError("Execution budget requires PostgreSQL asyncpg or psycopg")
    return create_async_engine(
        database_url,
        echo=echo,
        pool_pre_ping=True,
        pool_timeout=budget.pool_seconds,
        pool_size=pool_budget.size,
        max_overflow=pool_budget.max_overflow,
        connect_args=connect_args,
    )


def create_session_factory(engine: AsyncEngine) -> SessionFactory:
    """Create task-local AsyncSession instances with explicit transaction framing."""

    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


async def set_tenant_context(session: AsyncSession, organization_id: UUID) -> None:
    """Bind the current transaction to one tenant for PostgreSQL RLS."""

    await session.execute(
        text("SELECT set_config('request_engine.organization_id', :organization_id, true)"),
        {"organization_id": str(organization_id)},
    )


async def _set_discovery_handoff_context(session: AsyncSession) -> None:
    handoff_id = current_discovery_handoff_id()
    if handoff_id is None:
        return
    await session.execute(
        text("SELECT set_config('request_engine.discovery_handoff_id', :handoff_id, true)"),
        {"handoff_id": str(handoff_id)},
    )


async def set_actor_context(session: AsyncSession, actor: ActorContext) -> None:
    """Bind authenticated execution provenance to the current DB transaction."""

    await session.execute(
        text(
            """
            SELECT
                set_config('request_engine.organization_id', :organization_id, true),
                set_config('request_engine.authenticated_principal_id', :principal_id, true),
                set_config('request_engine.principal_kind', :principal_kind, true),
                set_config('request_engine.authentication_method', :authentication_method, true),
                set_config('request_engine.correlation_id', :correlation_id, true),
                set_config('request_engine.credential_id', :credential_id, true),
                set_config('request_engine.delegation_id', :delegation_id, true)
            """
        ),
        {
            "delegation_id": str(actor.delegation_id or ""),
            "organization_id": str(actor.organization_id),
            "principal_id": str(actor.principal_id),
            "principal_kind": actor.principal_kind.value,
            "authentication_method": actor.authentication_method,
            "correlation_id": str(actor.correlation_id),
            "credential_id": actor.credential_id or "",
        },
    )


async def set_platform_actor_context(
    session: AsyncSession,
    actor: PlatformActorContext,
) -> None:
    """Bind tenant-less Platform Principal provenance to one DB transaction."""

    await session.execute(
        text(
            """
            SELECT
                set_config('request_engine.authenticated_principal_id', :principal_id, true),
                set_config('request_engine.principal_kind', :principal_kind, true),
                set_config('request_engine.authentication_method', :authentication_method, true),
                set_config('request_engine.correlation_id', :correlation_id, true),
                set_config('request_engine.credential_id', :credential_id, true),
                set_config('request_engine.authority_revision', :authority_revision, true),
                set_config('request_engine.identity_binding_id', :identity_binding_id, true)
            """
        ),
        {
            "principal_id": str(actor.principal_id),
            "principal_kind": actor.principal_kind.value,
            "authentication_method": actor.authentication_method,
            "correlation_id": str(actor.correlation_id),
            "credential_id": actor.credential_id or "",
            "authority_revision": str(actor.authority_revision),
            "identity_binding_id": str(actor.identity_binding_id or ""),
        },
    )


@asynccontextmanager
async def tenant_transaction(
    session_factory: SessionFactory,
    organization_id: UUID,
) -> AsyncGenerator[AsyncSession]:
    """Open one tenant transaction and inherit trusted request provenance when present."""

    async with session_factory() as session, session.begin():
        actor = current_actor_context()
        if actor is not None:
            if actor.organization_id != organization_id:
                raise RuntimeError("task-local actor tenant does not match transaction tenant")
            await set_actor_context(session, actor)
        else:
            await set_tenant_context(session, organization_id)
        await _set_discovery_handoff_context(session)
        yield session


@asynccontextmanager
async def actor_transaction(
    session_factory: SessionFactory,
    actor: ActorContext,
) -> AsyncGenerator[AsyncSession]:
    """Open a transaction bound to trusted tenant and Principal provenance."""

    async with session_factory() as session, session.begin():
        await set_actor_context(session, actor)
        await _set_discovery_handoff_context(session)
        yield session


@asynccontextmanager
async def platform_actor_transaction(
    session_factory: SessionFactory,
    actor: PlatformActorContext,
) -> AsyncGenerator[AsyncSession]:
    """Open a tenant-less transaction bound to trusted Platform Principal provenance."""

    async with session_factory() as session, session.begin():
        await set_platform_actor_context(session, actor)
        yield session
