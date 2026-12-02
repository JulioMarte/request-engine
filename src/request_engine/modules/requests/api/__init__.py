from fastapi import FastAPI

from request_engine.modules.booking.contracts.consented_changes import ConsentedChangeBookingPort
from request_engine.modules.requests.adapters.db.admin_reader import (
    PostgresRequestAdministrationReader,
)
from request_engine.modules.requests.adapters.db.definition_management import (
    PostgresRequestDefinitionCommands,
)
from request_engine.modules.requests.adapters.db.request_commands import PostgresRequestCommands
from request_engine.modules.requests.adapters.db.request_definition_reader import (
    PostgresRequestDefinitionResolver,
)
from request_engine.modules.requests.adapters.db.request_reader import PostgresRequestReader
from request_engine.modules.requests.adapters.db.third_party_consent_commands import (
    PostgresThirdPartyConsentCommands,
)
from request_engine.modules.requests.adapters.db.third_party_consent_review import (
    PostgresThirdPartyConsentReview,
)
from request_engine.modules.requests.api.admin_router import create_administration_router
from request_engine.modules.requests.api.errors import request_error_handler
from request_engine.modules.requests.api.router import create_router
from request_engine.modules.requests.api.third_party_consent_routes import (
    create_third_party_consent_router,
)
from request_engine.modules.requests.application.errors import RequestError
from request_engine.modules.requests.contracts.third_party_consent import (
    ThirdPartyConsentNotificationPort,
)
from request_engine.platform.db.session import SessionFactory
from request_engine.platform.security.http import ActorResolver


def install_http(
    app: FastAPI,
    *,
    session_factory: SessionFactory,
    actor_resolver: ActorResolver,
) -> None:
    """Connect the Request module to the HTTP process through its owned surface."""

    commands = PostgresRequestCommands(session_factory)
    app.add_exception_handler(RequestError, request_error_handler)
    app.include_router(
        create_administration_router(
            PostgresRequestDefinitionCommands(session_factory),
            PostgresRequestAdministrationReader(session_factory),
            actor_resolver,
        )
    )
    app.include_router(
        create_router(
            create_handler=commands,
            record_result_handler=commands,
            complete_handler=commands,
            cancel_handler=commands,
            fail_handler=commands,
            reader=PostgresRequestReader(session_factory),
            definition_resolver=PostgresRequestDefinitionResolver(session_factory),
            actor_resolver=actor_resolver,
        )
    )


def install_third_party_consent_http(
    app: FastAPI,
    *,
    session_factory: SessionFactory,
    actor_resolver: ActorResolver,
    booking: ConsentedChangeBookingPort,
    notification: ThirdPartyConsentNotificationPort,
) -> None:
    """Connect the third-party consent envelope to Booking and Communications.

    Booking executes the consented change through its published port; the
    holder message is a Communications intent created in the same transaction
    as the envelope.
    """

    app.include_router(
        create_third_party_consent_router(
            commands=PostgresThirdPartyConsentCommands(
                session_factory, booking=booking, notification=notification
            ),
            review=PostgresThirdPartyConsentReview(session_factory, booking=booking),
            actor_resolver=actor_resolver,
        )
    )
