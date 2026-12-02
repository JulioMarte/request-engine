from typing import Any
from uuid import uuid4

import pytest
from psycopg import Connection

from request_engine.modules.booking.adapters.db.resource_creation_commands import (
    PostgresResourceCreationCommands,
)
from request_engine.modules.booking.application.commands.create_resource import (
    CreateResourceCommand,
    create_resource,
)
from request_engine.platform.db.session import SessionFactory

from .dummy_data import create_contextual_cardiology_scenario

PgConnection = Connection[Any]


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.postgres
async def test_create_resource_without_schedule_defers_location_assignment(
    admin_conn: PgConnection,
    session_factory: SessionFactory,
) -> None:
    """A Resource bootstrapped without weekly availability gets no location assignment.

    Current contract (commit 333cb131, proved also by
    tests/db/test_resource_weekly_availability.py): the initial
    ResourceLocationAssignment is materialized only together with its first
    availability windows; a bare Resource is assigned later through the semantic
    assignment command. The earlier "always assign" expectation of this test
    predates that decision.
    """
    scenario = create_contextual_cardiology_scenario(admin_conn)
    command = CreateResourceCommand(
        organization_id=scenario.organization_id,
        principal_id=scenario.principal_id,
        authority_party_id=scenario.authority_party_id,
        location_id=scenario.location_id,
        resource_key=f"unscheduled-{uuid4().hex}",
        display_name="Unscheduled Resource",
        capacity_model="exclusive",
        capacity_units=1,
        capability_ids=(),
        idempotency_key=f"create-resource-{uuid4().hex}",
        weekly_availability=(),
    )

    state = await create_resource(PostgresResourceCreationCommands(session_factory), command)

    assert state.resource_location_assignment_id is None
    assert state.weekly_availability == ()
    resource = admin_conn.execute(
        """
        SELECT display_name, active
        FROM request_engine.resources
        WHERE organization_id = %s AND id = %s
        """,
        (scenario.organization_id, state.resource_id),
    ).fetchone()
    assert resource == ("Unscheduled Resource", True)
    counts = admin_conn.execute(
        """
        SELECT
            (SELECT count(*) FROM request_engine.resource_location_assignments
             WHERE organization_id = %s AND resource_id = %s),
            (SELECT count(*) FROM request_engine.resource_location_availability AS a
             JOIN request_engine.resource_location_assignments AS r
               ON r.organization_id = a.organization_id
              AND r.id = a.resource_location_assignment_id
             WHERE r.organization_id = %s AND r.resource_id = %s)
        """,
        (
            scenario.organization_id,
            state.resource_id,
            scenario.organization_id,
            state.resource_id,
        ),
    ).fetchone()
    assert counts == (0, 0)
